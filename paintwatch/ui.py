from datetime import datetime
import time
from queue import Empty, Queue
import sys
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import __version__
from .clipboard import ClipboardActions
from .bridge import BrowserBridge
from .domain import (
    CURRENT_PRICE_STATUSES,
    WB_WALLET_MISSING,
    can_count,
    current_can_price,
    display_time,
    money,
    parse_batch,
    rub,
)
from .platform import SecretStore, autostart, extension_directory
from .table import Table
from .theme import apply_theme
from .worker import Worker


MARKETS = {"Все площадки": "", "Ozon": "ozon", "Wildberries": "wb"}
STATES = {
    "pending": "Ожидает",
    "sending": "Отправляется",
    "sent": "Отправлено",
    "uncertain": "Результат неизвестен",
    "blocked": "Отложено",
    "cancelled": "Отменено",
}


def sync_rows(tree, rows, cache, tags=None):
    """Update changed rows only, preserving selection and both scroll positions."""
    current = tuple(tree.get_children())
    wanted = tuple(iid for iid, _ in rows)
    wanted_set = set(wanted)
    removed = [iid for iid in current if iid not in wanted_set]
    if removed:
        tree.delete(*removed)
    existing = set(current)
    for index, (iid, values) in enumerate(rows):
        options = {"values": values}
        if tags is not None:
            options["tags"] = tags[iid]
        if iid not in existing:
            tree.insert("", index, iid=iid, **options)
        elif cache.get(iid) != options:
            tree.item(iid, **options)
        cache[iid] = options
    for iid in removed:
        cache.pop(iid, None)
    if current != wanted and tree.get_children() != wanted:
        tree.set_children("", *wanted)


class Window:
    def __init__(self, store, vault, smoke=False):
        self.store, self.vault = store, vault
        self.root = tk.Tk()
        self.root.title(f"PaintWatch {__version__} — мониторинг цен")
        self.root.geometry("1280x820")
        self.root.minsize(1020, 650)
        apply_theme(self.root)
        self.actions = Queue()
        self.pending = []
        self.row_cache = {}
        self.tray = None
        self.closing = False
        self.smoke = smoke
        import secrets

        pairing = SecretStore(store.directory, "extension.dpapi")
        key = pairing.read()
        if not key:
            key = secrets.token_urlsafe(32)
            pairing.save(key)
        self.bridge = BrowserBridge(store, key)
        self.worker = Worker(store, vault, bridge=self.bridge)
        self.status = tk.StringVar()
        self.search = tk.StringVar()
        self.market = tk.StringVar(value="Все площадки")
        header = ttk.Frame(self.root, style="Header.TFrame", padding=(22, 12))
        header.pack(fill="x")
        mark = tk.Canvas(
            header, width=31, height=31, highlightthickness=0, background="#2466e9"
        )
        mark.pack(side="left", padx=(0, 10))
        mark.create_line(
            6, 10, 6, 22, 25, 22, 25, 10, 16, 17, 6, 10, fill="white", width=2
        )
        ttk.Label(header, text="PaintWatch", style="Title.TLabel").pack(side="left")
        ttk.Label(header, text=__version__, style="Header.TLabel").pack(
            side="left", padx=10
        )
        self.monitor_button = ttk.Button(
            header, style="Primary.TButton", command=self.toggle
        )
        self.monitor_button.pack(side="right", padx=(18, 0))
        self.monitor_state = ttk.Label(header, style="Header.TLabel")
        self.monitor_state.pack(side="right")
        ttk.Label(header, text="•", style="Header.TLabel").pack(side="right", padx=10)
        self.connection = ttk.Label(header, style="Header.TLabel")
        self.connection.pack(side="right")
        outer = ttk.Frame(self.root, padding=(12, 6, 12, 9))
        outer.pack(fill="both", expand=True)
        self.notebook = ttk.Notebook(outer)
        self.notebook.pack(fill="both", expand=True)
        self.products_tab = ttk.Frame(self.notebook, padding=12)
        self.stats_tab = ttk.Frame(self.notebook, padding=16)
        self.tags_tab = ttk.Frame(self.notebook, padding=12)
        self.settings_page = ttk.Frame(self.notebook)
        canvas = tk.Canvas(
            self.settings_page, highlightthickness=0, background="#f1f5f9"
        )
        scroll = ttk.Scrollbar(
            self.settings_page, orient="vertical", command=canvas.yview
        )
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        self.settings_tab = ttk.Frame(canvas, padding=16)
        content = canvas.create_window((0, 0), window=self.settings_tab, anchor="nw")
        self.settings_tab.bind(
            "<Configure>",
            lambda event: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(
                content, width=max(event.width, self.settings_tab.winfo_reqwidth())
            ),
        )
        self.queue_tab = ttk.Frame(self.notebook, padding=12)
        self.log_tab = ttk.Frame(self.notebook, padding=12)
        for tab, title in (
            (self.products_tab, "Товары"),
            (self.stats_tab, "Статистика"),
            (self.tags_tab, "Теги и пороги"),
            (self.settings_page, "Настройки"),
            (self.queue_tab, "Уведомления"),
            (self.log_tab, "События"),
        ):
            self.notebook.add(tab, text=title)
        self._products()
        self._statistics()
        self._tags()
        self._settings()
        self._queue()
        self.log = tk.Text(
            self.log_tab,
            state="disabled",
            wrap="word",
            font=("Consolas", 10),
            relief="flat",
        )
        self.log.pack(fill="both", expand=True)
        footer = ttk.Frame(outer)
        footer.pack(fill="x", pady=(3, 0))
        ttk.Button(footer, text="Выход", command=self.exit).pack(side="right")
        ttk.Button(footer, text="Резервная копия", command=self.backup).pack(
            side="right", padx=8
        )
        ttk.Label(footer, textvariable=self.status, style="Muted.TLabel").pack(
            side="left", padx=10
        )
        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        self.refresh()

    def _statistics(self):
        heading = ttk.Frame(self.stats_tab)
        heading.pack(fill="x", pady=(4, 14))
        ttk.Label(
            heading, text="Проверки в Chrome", font=("Segoe UI", -19, "bold")
        ).pack(side="left")
        self.stats_window = ttk.Label(heading, style="Muted.TLabel")
        self.stats_window.pack(side="right")
        self.stats_labels = {}
        for market, title, color in (
            ("wb", "Wildberries", "#812eb6"),
            ("ozon", "Ozon", "#1e5bd7"),
        ):
            panel = ttk.Frame(self.stats_tab, style="Panel.TFrame", padding=(18, 14))
            panel.pack(fill="x", pady=(0, 12))
            ttk.Label(panel, text=title, foreground=color, style="Number.TLabel").grid(
                row=0, column=0, columnspan=3, sticky="w"
            )
            fields = self.stats_labels[market] = {}
            fields["state"] = ttk.Label(panel, style="Metric.TLabel")
            fields["state"].grid(row=0, column=3, columnspan=4, sticky="e")
            ttk.Separator(panel).grid(
                row=1, column=0, columnspan=7, sticky="ew", pady=12
            )
            for i, (key, label) in enumerate(
                (
                    ("completed", "Всего"),
                    ("prices", "С ценой"),
                    ("sold_out", "Закончились"),
                    ("failed", "Сбои"),
                    ("per_minute", "Успешно / мин"),
                    ("average_seconds", "Среднее, с"),
                    ("p95_seconds", "95-й перц., с"),
                )
            ):
                panel.columnconfigure(i, weight=1, uniform="stat")
                ttk.Label(panel, text=label, style="Metric.TLabel").grid(
                    row=2, column=i, sticky="w"
                )
                fields[key] = ttk.Label(panel, style="Number.TLabel")
                fields[key].grid(row=3, column=i, sticky="w", pady=(3, 0))
        self.stats_queue = ttk.Label(self.stats_tab, font=("Segoe UI", -14, "bold"))
        self.stats_queue.pack(anchor="w", pady=(6, 10))
        ttk.Label(
            self.stats_tab,
            style="Muted.TLabel",
            justify="left",
            wraplength=935,
            text="Темп учитывает подтверждённые цены и отсутствие товара. Время отсчитывается от выдачи задания до результата.\nПоследний столбец показывает, за сколько секунд завершились 95% проверок. Сбои включают неподтверждённые цены.",
        ).pack(anchor="w")

    def _refresh_statistics(self, load):
        stats = load["performance"]
        self.stats_window.configure(
            text=f"Последние {stats['window_seconds']} с   ·   Обновлено в {time.strftime('%H:%M:%S')}"
        )
        self.stats_queue.configure(
            text=f"В работе {load['active']} из {load['parallelism']}   ·   Готовы к проверке {load['eligible']}   ·   Без успешной проверки {stats['unchecked']}"
        )
        for market, fields in self.stats_labels.items():
            summary = stats["by_market"][market]
            paused = market in load["paused_markets"]
            state = (
                "Пауза площадки"
                if paused
                else "Ожидание"
                if not load["monitoring"]
                else "В очереди мониторинга"
            )
            fields["state"].configure(
                text=f"{state}   ·   В работе {load['active_by_market'][market]}",
                foreground="#b13439" if paused else "#50647d",
            )
            for key, label in fields.items():
                if key == "state":
                    continue
                value = summary[key]
                color = (
                    "#b13439"
                    if key == "failed" and value
                    else "#087a67"
                    if key == "per_minute"
                    else "#14253d"
                )
                label.configure(
                    text="—" if value is None else str(value).replace(".", ","),
                    foreground=color,
                )

    def _products(self):
        summary = ttk.Frame(self.products_tab, style="Panel.TFrame", padding=(0, 8))
        summary.pack(fill="x", pady=(0, 10))
        self.metrics = {}
        for i, (key, label, color) in enumerate(
            (
                ("total", "Всего товаров", "#14253d"),
                ("active", "Проверяется", "#1e5bd7"),
                ("ready", "Готовы к проверке", "#14253d"),
                ("speed", "Успешно в минуту", "#087a67"),
                ("wb", "Ошибки WB", "#14253d"),
                ("ozon", "Ошибки Ozon", "#14253d"),
            )
        ):
            summary.columnconfigure(i, weight=1, uniform="metric")
            box = ttk.Frame(summary, style="Panel.TFrame")
            box.grid(row=0, column=i, sticky="ew", padx=12)
            ttk.Label(box, text=label, style="Metric.TLabel").pack(anchor="w")
            value = ttk.Label(box, style="Number.TLabel", foreground=color)
            value.pack(anchor="w", pady=(2, 0))
            self.metrics[key] = value

        bar = ttk.Frame(self.products_tab)
        bar.pack(fill="x", pady=(0, 9))
        ttk.Button(
            bar, text="+ Добавить", style="Primary.TButton", command=self.add
        ).pack(side="left")
        ttk.Button(bar, text="Проверить все сейчас", command=self.scan_all).pack(
            side="left", padx=6
        )
        self.verification_buttons = {}
        for market, label in (("ozon", "Ozon"), ("wb", "WB")):
            group = ttk.Frame(bar)
            group.pack(side="right", padx=(12, 0))
            for command, title in (
                ("open_site", f"Капча {label}"),
                ("resume_site", f"Прошёл {label}"),
            ):
                button = ttk.Button(
                    group,
                    text=title,
                    command=lambda c=command, m=market: self.submit(c, m),
                )
                button.pack(side="left", padx=(2, 0))
                self.verification_buttons[command, market] = button
        self.scan_status = tk.StringVar()
        ttk.Label(bar, textvariable=self.scan_status, style="Muted.TLabel").pack(
            side="left", padx=4
        )

        filters = ttk.Frame(self.products_tab)
        filters.pack(fill="x", pady=(0, 9))
        ttk.Label(filters, text="Поиск").pack(side="left")
        entry = ttk.Entry(filters, textvariable=self.search, width=12)
        ClipboardActions(entry)
        entry.pack(side="left", fill="x", expand=True, padx=8)
        self.root.bind(
            "<Control-f>",
            lambda _: entry.focus_set() if entry.winfo_viewable() else None,
        )
        self.tag_filter = tk.StringVar(value="Все теги")
        self.state_filter = tk.StringVar(value="Все статусы")

        def select(variable, values, width):
            combo = ttk.Combobox(
                filters,
                textvariable=variable,
                values=values,
                state="readonly",
                width=width,
            )
            combo.pack(side="left", padx=(0, 8))
            return combo

        select(self.market, list(MARKETS), 15)
        self.tags_filter_box = select(self.tag_filter, ["Все теги"], 14)
        select(
            self.state_filter,
            [
                "Все статусы",
                "С ошибками",
                "Ниже порога",
                "Товар закончился",
                "Проверено",
                "Проверяется",
                "Ожидает проверки",
                "Нужна ручная проверка",
                "Пауза",
            ],
            23,
        )
        ttk.Button(filters, text="Сбросить", command=self.reset_filters).pack(
            side="left", padx=(0, 8)
        )
        columns = ttk.Button(
            filters,
            text="Столбцы ▾",
            command=lambda: self.tree.popup(
                columns.winfo_rootx(), columns.winfo_rooty() + columns.winfo_height()
            ),
        )
        columns.pack(side="right")
        self.tree = Table(
            self.products_tab,
            self.store,
            "products",
            [
                ("id", "№", 52),
                ("market", "Площадка", 100),
                ("name", "Товар", 164),
                ("price", "Цена", 102),
                ("can_price", "За баллончик", 133),
                ("threshold", "Порог", 102),
                ("tag", "Тег", 88),
                ("status", "Статус", 175),
                ("last_success", "Проверено", 164),
                ("article", "Артикул", 138),
                ("next_check", "Следующая проверка", 204),
                ("seller", "Продавец", 136),
            ],
            hidden=("article", "next_check", "seller"),
            sort=self.sort_products,
            edit=self.edit,
        )
        self.tree.bind("<<TreeviewSelect>>", lambda _: self.show_details())
        self.tree.tag_configure("stripe", background="#f6f9fd")
        self.tree.tag_configure("issue", foreground="#b13439")
        self.tree.tag_configure("muted", foreground="#697e96")
        self.tree.tag_configure("below", foreground="#007459")
        self.sort_key = "id"
        self.descending = True
        self.tree.heading("id", text="№ ▼")
        self.products = []
        for var in (self.search, self.market, self.state_filter, self.tag_filter):
            var.trace_add("write", lambda *_: self.filter_products())

        buttons = ttk.Frame(self.products_tab)
        buttons.pack(fill="x", pady=(9, 6))
        self.shown = ttk.Label(buttons, style="Muted.TLabel")
        self.shown.pack(side="right")
        self.row_actions = []
        for title, action in (
            ("Проверить товар", self.check),
            ("Открыть карточку", self.open_card),
            ("Изменить", self.edit),
            ("История", self.history),
            ("Отключить товар", self.pause),
            ("Удалить", self.delete),
        ):
            button = ttk.Button(
                buttons,
                text=title,
                command=action,
                style="Delete.TButton" if action == self.delete else "TButton",
            )
            button.pack(side="left", padx=(0, 6))
            self.row_actions.append(button)
            if action == self.pause:
                self.enable_button = button
            elif action == self.check:
                self.check_button = button

        self.details = tk.StringVar()
        panel = ttk.Frame(self.products_tab)
        panel.pack(fill="x")
        self.info = tk.Text(
            panel,
            height=3,
            wrap="word",
            font=("Segoe UI", -13),
            background="#f1f5f9",
            foreground="#50647d",
            relief="flat",
            highlightthickness=0,
            state="disabled",
        )
        scroll = ttk.Scrollbar(panel, orient="vertical", command=self.info.yview)
        self.info.configure(
            yscrollcommand=lambda a, b: self._scroll_details(scroll, a, b)
        )
        self.info.pack(side="left", fill="x", expand=True)

    @staticmethod
    def _scroll_details(scroll, start, end):
        scroll.set(start, end)
        if float(start) > 0 or float(end) < 1:
            scroll.pack(side="right", fill="y")
        else:
            scroll.pack_forget()

    def _tags(self):
        ttk.Label(
            self.tags_tab,
            text="Уведомление — при цене ниже порога; повторное — при снижении ещё минимум на 15 ₽ от последнего отправленного. Изменение порога само по себе не вызывает рассылку.",
            wraplength=1050,
        ).pack(anchor="w", pady=(0, 12))
        self.tags_tree = Table(
            self.tags_tab,
            self.store,
            "tags",
            [("name", "Тег", 220), ("threshold", "Порог", 200)],
        )
        bar = ttk.Frame(self.tags_tab)
        bar.pack(anchor="w", pady=10)
        ttk.Button(bar, text="+ Добавить тег", command=self.add_tag).pack(
            side="left", padx=(0, 8)
        )
        ttk.Button(bar, text="Изменить выбранный порог", command=self.edit_tag).pack(
            side="left"
        )

    def _settings(self):
        self.token = tk.StringVar()
        self.chat = tk.StringVar(value=self.store.setting("chat_id"))
        self.owner_id = tk.StringVar(value=self.store.setting("owner_id"))
        self.interval = tk.StringVar(value=str(self.store.interval()))
        self.parallelism = tk.StringVar(value=str(self.store.parallelism()))
        self.check_timeout = tk.StringVar(value=str(self.store.check_timeout()))
        self.dest = tk.StringVar(value=self.store.setting("wb_dest", "-1257786"))
        self.startup = tk.BooleanVar(value=self.store.setting("autostart", "0") == "1")
        self.auto_open_chrome = tk.BooleanVar(
            value=self.store.setting("auto_open_chrome", "1") == "1"
        )
        self.notify_extension = tk.BooleanVar(
            value=self.store.setting("notify_extension", "1") == "1"
        )
        self.restart_chrome = tk.BooleanVar(
            value=self.store.setting("restart_chrome", "0") == "1"
        )
        form = ttk.Frame(self.settings_tab)
        form.pack(anchor="nw", fill="x")
        rows = [
            ("Токен Telegram-бота", self.token),
            ("ID группы (отрицательное число)", self.chat),
            ("Интервал, секунд (0 — непрерывно)", self.interval),
            ("Регион WB: dest", self.dest),
        ]
        for row, (label, variable) in enumerate(rows):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=8)
            parent = form
            if variable is self.chat:
                parent = ttk.Frame(form)
                parent.grid(row=row, column=1, sticky="w", padx=16)
            entry = ttk.Entry(
                parent,
                textvariable=variable,
                width=20 if variable is self.chat else 58,
                show="•" if variable is self.token else "",
            )
            ClipboardActions(entry)
            if variable is self.chat:
                entry.pack(side="left")
                ttk.Label(parent, text="Ваш ID для ЛС:").pack(side="left", padx=8)
                owner_entry = ttk.Entry(parent, textvariable=self.owner_id, width=20)
                ClipboardActions(owner_entry)
                owner_entry.pack(side="left")
            else:
                entry.grid(row=row, column=1, sticky="w", padx=16)
        ttk.Label(form, text="Параллельно / лимит времени").grid(
            row=4, column=0, sticky="w", pady=8
        )
        pool = ttk.Frame(form)
        pool.grid(row=4, column=1, sticky="w", padx=16)
        for label, variable in (
            ("карточек (1–32)", self.parallelism),
            ("секунд (1–120)", self.check_timeout),
        ):
            entry = ttk.Entry(pool, textvariable=variable, width=7)
            ClipboardActions(entry)
            entry.pack(side="left")
            ttk.Label(pool, text=label).pack(side="left", padx=(4, 12))
        ttk.Label(form, text="Браузер мониторинга и ссылок").grid(
            row=5, column=0, sticky="w", pady=8
        )
        browser = ttk.Frame(form)
        browser.grid(row=5, column=1, sticky="w", padx=16)
        ttk.Label(browser, text="Google Chrome").pack(side="left", padx=(0, 12))
        if sys.platform == "win32":
            ttk.Checkbutton(
                browser,
                text="Открывать Chrome, если он закрылся во время проверок",
                variable=self.auto_open_chrome,
            ).pack(side="left")
        link = ttk.Frame(form)
        link.grid(row=6, column=1, sticky="w", padx=16, pady=4)
        ttk.Label(form, text="Связь с расширением").grid(
            row=6, column=0, sticky="nw", pady=8
        )
        ttk.Checkbutton(
            link,
            text="Уведомлять меня в Telegram об обрыве связи и восстановлении",
            variable=self.notify_extension,
        ).pack(anchor="w")
        if sys.platform == "win32":
            ttk.Checkbutton(
                link,
                text="Перезапускать выделенный Chrome после 2 минут без связи",
                variable=self.restart_chrome,
            ).pack(anchor="w")
            ttk.Label(
                link,
                text="Оставьте активной заглушку PaintWatch в единственном окне Chrome.\nПри перезапуске закроются все его вкладки. Несохранённые данные могут пропасть.",
                style="Muted.TLabel",
            ).pack(anchor="w", pady=(0, 4))
        ttk.Checkbutton(
            link, text="Запускать PaintWatch при входе в Windows", variable=self.startup
        ).pack(anchor="w")
        ttk.Label(form, text="Код подключения расширения").grid(
            row=7, column=0, sticky="w", pady=8
        )
        pairing = ttk.Frame(form)
        pairing.grid(row=7, column=1, sticky="w", padx=16)
        self.pairing_display = tk.StringVar(value=self.bridge.key)
        ttk.Entry(
            pairing,
            textvariable=self.pairing_display,
            state="readonly",
            show="•",
            width=38,
        ).pack(side="left")
        ttk.Button(pairing, text="Скопировать код", command=self.copy_pairing).pack(
            side="left", padx=8
        )
        ttk.Button(
            form, text="Открыть папку расширения", command=self.open_extension
        ).grid(row=8, column=1, sticky="w", padx=16, pady=6)
        self.extension_status = tk.StringVar(value="Расширение ещё не подключено")
        ttk.Label(
            self.settings_tab, textvariable=self.extension_status, style="Muted.TLabel"
        ).pack(anchor="w", pady=4)
        try:
            saved = bool(self.vault.read())
        except RuntimeError:
            saved = False
        self.telegram_status = tk.StringVar()
        ttk.Label(
            self.settings_tab,
            textvariable=self.telegram_status,
            style="Muted.TLabel",
            wraplength=1060,
        ).pack(anchor="w")
        self.token_status = tk.StringVar(
            value="Токен сохранён" if saved else "Токен не задан"
        )
        ttk.Label(
            self.settings_tab, textvariable=self.token_status, style="Muted.TLabel"
        ).pack(anchor="w", pady=8)
        bar = ttk.Frame(self.settings_tab)
        bar.pack(anchor="w", pady=12)
        for label, action in (
            ("Сохранить", self.save_settings),
            ("Проверить доступ Telegram", lambda: self.submit("diagnose")),
            ("Отправить тест в группу", lambda: self.submit("test")),
            ("Удалить токен", self.clear_token),
        ):
            ttk.Button(bar, text=label, command=action).pack(side="left", padx=(0, 8))
        ttk.Label(
            self.settings_tab,
            text="В Google Chrome загрузите папку extension.\nВ его окне вставьте код подключения. Чтобы закрыть Chrome вручную, сначала остановите мониторинг.\nАвтоочистка расширения раз в 30 минут оставляет одну служебную вкладку. Лимит задаёт число одновременных проверок.\nПустое поле токена сохраняет прежний токен. В Windows токен защищён DPAPI.\nСон и выключение останавливают мониторинг. CAPTCHA проходится вручную в обычном браузере.",
            wraplength=1060,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=16)

    def _queue(self):
        ttk.Label(
            self.queue_tab,
            text="При неизвестном результате отправки сначала проверьте группу по номеру события. Повтор может создать дубликат.",
            wraplength=1050,
        ).pack(anchor="w", pady=(0, 12))
        self.queue_tree = Table(
            self.queue_tab,
            self.store,
            "notifications",
            [
                ("id", "Событие", 65),
                ("name", "Товар", 240),
                ("price", "Цена события", 120),
                ("state", "Доставка", 160),
                ("error", "Причина", 400),
            ],
        )
        ttk.Button(
            self.queue_tab, text="Повторить выбранное событие", command=self.retry
        ).pack(anchor="w", pady=10)

    def selected(self):
        selection = self.tree.selection()
        return self.store.product(int(selection[0])) if selection else None

    def sort_products(self, key):
        self.tree.heading(self.sort_key, text=self.tree.titles[self.sort_key])
        self.descending = not self.descending if self.sort_key == key else False
        self.sort_key = key
        arrow = "▼" if self.descending else "▲"
        self.tree.heading(key, text=f"{self.tree.titles[key]} {arrow}")
        self.filter_products()
        self.tree.yview_moveto(0)

    def reset_filters(self):
        for var, value in (
            (self.search, ""),
            (self.market, "Все площадки"),
            (self.tag_filter, "Все теги"),
            (self.state_filter, "Все статусы"),
        ):
            if var.get() != value:
                var.set(value)

    def filter_products(self):
        query = self.search.get().strip().casefold()
        market = MARKETS[self.market.get()]
        tag = self.tag_filter.get()
        state = self.state_filter.get()
        matches = []
        for p in self.products:
            if market and p["market"] != market:
                continue
            if tag != "Все теги" and tag != p["tag"]:
                continue
            if (
                query
                and query not in f"{p['name']} {p['article']} {p['tag']}".casefold()
            ):
                continue
            if not (
                state in ("Все статусы", p["status"])
                or (state == "С ошибками" and p["enabled"] and p["issue"])
                or (state == "Ниже порога" and p["below_threshold"])
                or (state == "Проверяется" and p["status"].startswith("Проверяется"))
            ):
                continue
            matches.append(p)
        key = self.sort_key

        def value(p):
            v = p[key]
            return v.casefold() if isinstance(v, str) else v

        # Empty prices and missing timestamps always go below known values.
        present = [p for p in matches if p[key] not in (None, "", 0)]
        missing = [p for p in matches if p[key] in (None, "", 0)]
        present.sort(key=value, reverse=self.descending)
        rows = []
        tags = {}
        for index, p in enumerate(present + missing):
            iid = str(p["id"])
            tags[iid] = ("stripe", p["style"]) if index % 2 else (p["style"],)
            rows.append(
                (
                    iid,
                    (
                        p["id"],
                        "Ozon" if p["market"] == "ozon" else "WB",
                        p["name"],
                        "—" if p["issue"] == WB_WALLET_MISSING else rub(p["price"]),
                        rub(p["can_price"]),
                        rub(p["threshold"]),
                        p["tag"],
                        p["status"],
                        display_time(p["last_success"]),
                        p["article"],
                        display_time(p["next_check"]),
                        p["seller"] or "—",
                    ),
                )
            )
        sync_rows(self.tree, rows, self.row_cache.setdefault(self.tree, {}), tags)
        self.shown.configure(text=f"Показано {len(rows)} из {len(self.products)}")
        self.show_details()

    def refresh(self):
        self.products = self.store.products()
        issues = {"wb": 0, "ozon": 0}
        for p in self.products:
            p["can_price"] = current_can_price(p)
            p["below_threshold"] = (
                p["enabled"]
                and not p["issue"]
                and p["status"] in CURRENT_PRICE_STATUSES
                and p["price"] is not None
                and p["price"] < p["threshold"]
            )
            if not p["enabled"]:
                p["status"] = "Пауза"
                p["next_check"] = 0
                p["style"] = "muted"
            elif p["issue"]:
                issues[p["market"]] += 1
                p["style"] = "issue"
            elif p["status"] == "Товар закончился":
                p["style"] = "muted"
            elif p["below_threshold"]:
                p["style"] = "below"
            else:
                p["style"] = "normal"
        self.filter_products()
        tags = self.store.tags()
        self.tags_filter_box.configure(
            values=["Все теги", *(tag["name"] for tag in tags)]
        )

        sync_rows(
            self.tags_tree,
            [(tag["name"], (tag["name"], rub(tag["threshold"]))) for tag in tags],
            self.row_cache.setdefault(self.tags_tree, {}),
        )
        queue_rows = []
        for e in self.store.queue(limit=500):
            queue_rows.append(
                (
                    str(e["id"]),
                    (
                        e["id"],
                        e["name"],
                        rub(e["price"]),
                        STATES[e["state"]],
                        e["error"],
                    ),
                ),
            )
        sync_rows(
            self.queue_tree, queue_rows, self.row_cache.setdefault(self.queue_tree, {})
        )
        active = self.store.setting("monitoring", "0") == "1"
        connected = time.time() - self.store.monitor_last_seen() < 90
        load = self.bridge.status()
        self._refresh_statistics(load)
        if self.notebook.select() != str(self.settings_page):
            self.interval.set(str(self.store.interval()))
            self.parallelism.set(str(self.store.parallelism()))
            self.check_timeout.set(str(self.store.check_timeout()))
        self.extension_status.set(
            f"Google Chrome · подключено · активных: {load['active']} · готовы к проверке: {load['eligible']}"
            if connected
            else "Ожидаем расширение · Google Chrome"
        )
        self.telegram_status.set(
            self.store.setting("telegram_control_error")
            or self.store.setting("telegram_menu_error")
            or "ЛС: сохраните токен, отправьте боту /id, укажите Ваш ID. Команды: /help"
        )
        self.scan_status.set(f"Осталось {load['manual']}" if load["manual"] else "")
        self.monitor_button.configure(
            text="Остановить" if load["monitoring"] else "Запустить"
        )
        self.monitor_state.configure(
            text="Мониторинг включён"
            if active
            else "Разовая проверка"
            if load["manual"]
            else "Мониторинг остановлен",
            foreground="#7bedc5" if load["monitoring"] else "#c5d6ee",
        )
        self.connection.configure(
            text="Chrome подключён" if connected else "Ожидание Chrome"
        )
        self.metrics["total"].configure(text=len(self.products))
        self.metrics["active"].configure(
            text=f"{load['active']} / {load['parallelism']}"
        )
        self.metrics["ready"].configure(text=load["eligible"])
        self.metrics["speed"].configure(
            text=str(load["performance"]["per_minute"]).replace(".", ",")
        )
        for market, count in issues.items():
            self.metrics[market].configure(
                text=count, foreground="#b13439" if count else "#14253d"
            )

    def show_details(self):
        p = self.selected()
        for button in self.row_actions:
            button.configure(state="normal" if p else "disabled")
        self.enable_button.configure(
            text="Включить товар" if p and not p["enabled"] else "Отключить товар"
        )
        if not p:
            text = "Выберите товар для действий с карточкой. Поиск работает по названию, артикулу и тегу.\nПотяните заголовок для переноса столбца или его границу для изменения ширины."
        else:
            if not p["enabled"]:
                self.check_button.configure(state="disabled")
            status = p["issue"] or p["status"]
            if p["issue"] == WB_WALLET_MISSING and p["price"] is not None:
                status += f" · Последняя цена {rub(p['price'])}"
            unit = current_can_price(p)
            if unit is not None:
                status += f" · {can_count(p['tag'])} шт. · {rub(unit)} за баллончик"
            schedule = (
                f"Следующая проверка {display_time(p['next_check'])}"
                if p["enabled"]
                else "Товар отключён"
            )
            text = (
                f"{p['name']}  ·  {p['url']}\n{status}  ·  {schedule}\n"
                f"Цвет: {p['color'] or '—'}   ·   Объём: {p['volume'] or '—'}   ·   Упаковка: {p['pack'] or '—'}   ·   Продавец: {p['seller'] or 'не подтверждён'}"
            )
        if self.details.get() != text:
            self.details.set(text)
            self.info.configure(state="normal")
            self.info.delete("1.0", "end")
            self.info.insert("1.0", text)
            self.info.configure(state="disabled")

    def toggle(self):
        active = self.bridge.status()["monitoring"]
        if active:
            self.store.stop_monitoring()
        else:
            self.store.configure({"monitoring": 1})
        self.status.set("Мониторинг остановлен" if active else "Мониторинг включён")
        self.refresh()

    def scan_all(self):
        count = self.store.request_scan()
        self.status.set(
            f"Разовая проверка: {count} товаров. Для проверки нужен Chrome с подключённым расширением"
        )
        self.refresh()

    def add_tag(self):
        from tkinter.simpledialog import askstring

        name = askstring(
            "Новый тег", "Название тега, например #montana:", parent=self.root
        )
        if name is None:
            return
        value = askstring("Порог тега", "Порог цены в рублях:", parent=self.root)
        if value is None:
            return
        try:
            tag = self.store.add_tag(name, money(value))
            self.refresh()
            self.tags_tree.selection_set(tag)
            self.status.set(f"Добавлен тег {tag}")
        except ValueError as error:
            messagebox.showerror("Тег", str(error), parent=self.root)

    def add(self):
        ProductDialog(self)

    def edit(self):
        if p := self.selected():
            ProductDialog(self, p)

    def pause(self):
        if p := self.selected():
            self.store.enable(p["id"], not p["enabled"])
            self.refresh()

    def delete(self):
        if (p := self.selected()) and messagebox.askyesno(
            "Удалить товар",
            f"Удалить «{p['name']}» вместе с историей и очередью?",
            parent=self.root,
        ):
            self.store.delete(p["id"])
            self.refresh()

    def check(self):
        product = self.selected()
        if not product:
            self.status.set("Выберите одну карточку в таблице")
            return
        if not self.store.request_single_check(product["id"]):
            self.status.set("Карточка на паузе или удалена")
            return
        self.status.set(
            f"Запрошена проверка артикула {product['article']} · Google Chrome"
        )
        self.refresh()

    def open_card(self):
        if p := self.selected():
            self.submit("open", p["id"])

    def submit(self, command, value=None):
        if self.smoke:
            return
        self.status.set("Выполняется…")
        self.pending.append(self.worker.submit(command, value))

    def edit_tag(self):
        if not self.tags_tree.selection():
            return
        name = self.tags_tree.selection()[0]
        from tkinter.simpledialog import askstring

        tag = next(t for t in self.store.tags() if t["name"] == name)
        value = askstring(
            "Порог тега",
            f"Новый порог {name}, ₽:",
            initialvalue=f"{tag['threshold'] / 100:.2f}",
            parent=self.root,
        )
        if value is not None:
            try:
                self.store.edit_tag(name, money(value))
                self.refresh()
            except ValueError as error:
                messagebox.showerror("Порог", str(error), parent=self.root)

    def history(self):
        if not (p := self.selected()):
            return
        dialog = tk.Toplevel(self.root)
        dialog.title(f"История — {p['name']}")
        dialog.geometry("820x500")
        table = Table(
            dialog,
            self.store,
            "history",
            [("time", "Время", 185), ("price", "Цена", 130), ("name", "Источник", 450)],
        )
        for row in self.store.history(p["id"]):
            table.insert(
                "",
                "end",
                values=(
                    display_time(row["observed_at"]),
                    rub(row["price"]),
                    row["source"],
                ),
            )

    def save_settings(self):
        try:
            chat = self.chat.get().strip()
            if chat and (not chat.lstrip("-").isdigit() or int(chat) >= 0):
                raise ValueError("ID группы должен быть отрицательным целым числом")
            owner = self.owner_id.get().strip()
            if owner and (not owner.isdigit() or int(owner) <= 0):
                raise ValueError(
                    "Ваш Telegram ID должен быть положительным числом. Узнать: /id в личном чате с ботом"
                )
            seconds = int(self.interval.get())
            if not 0 <= seconds <= 2**63 - 1 - int(time.time()):
                raise ValueError(
                    "Интервал должен быть неотрицательным целым числом секунд в пределах SQLite"
                )
            parallelism = int(self.parallelism.get())
            timeout = int(self.check_timeout.get())
            if not 1 <= parallelism <= 32 or not 1 <= timeout <= 120:
                raise ValueError(
                    "Параллельно: 1–32 карточки. Лимит времени: 1–120 секунд"
                )
            dest = self.dest.get().strip()
            if not dest.lstrip("-").isdigit():
                raise ValueError("Регион WB должен быть числовым dest")
            if self.restart_chrome.get() and not self.auto_open_chrome.get():
                raise ValueError(
                    "Для перезапуска включите открытие Chrome при закрытии окна"
                )
            token = self.token.get().strip()
            if token:
                import re

                if not re.fullmatch(r"\d{5,15}:[A-Za-z0-9_-]{25,}", token):
                    raise ValueError("Неверный формат токена")
                self.vault.save(token)
                self.token.set("")
                self.token_status.set(
                    "Токен сохранён"
                    if sys.platform == "win32"
                    else "Токен хранится только до закрытия приложения (не Windows)"
                )
            if sys.platform == "win32":
                autostart(self.startup.get())
            elif self.startup.get():
                raise ValueError("Автозапуск доступен только в Windows")
            changed_interval = seconds != self.store.interval()
            self.store.configure(
                {
                    "chat_id": chat,
                    "owner_id": owner,
                    "interval": seconds,
                    "parallelism": parallelism,
                    "check_timeout": timeout,
                    "wb_dest": dest,
                    "autostart": int(self.startup.get()),
                    "auto_open_chrome": int(self.auto_open_chrome.get()),
                    "notify_extension": int(self.notify_extension.get()),
                    "restart_chrome": int(self.restart_chrome.get()),
                }
            )
            if changed_interval:
                self.store.request_check()
            self.status.set("Настройки сохранены")
        except (ValueError, RuntimeError, OSError) as error:
            messagebox.showerror("Настройки", str(error), parent=self.root)

    def clear_token(self):
        self.vault.clear()
        self.token.set("")
        self.token_status.set("Токен удалён")

    def copy_pairing(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.bridge.key)
        self.status.set(
            "Код скопирован. Вставьте его в окно расширения PaintWatch в браузере"
        )

    def open_extension(self):
        import os

        folder = extension_directory()
        if sys.platform == "win32" and folder.is_dir():
            os.startfile(str(folder))
        else:
            messagebox.showinfo("Папка расширения", str(folder), parent=self.root)

    def retry(self):
        if not self.queue_tree.selection():
            return
        oid = int(self.queue_tree.selection()[0])
        event = next((e for e in self.store.queue() if e["id"] == oid), None)
        if not event or event["state"] not in ("uncertain", "blocked"):
            return
        if messagebox.askyesno(
            "Повтор отправки",
            f"Проверьте событие №{oid} в группе. Повтор может создать дубликат. Отправить повторно после свежей проверки цены?",
            parent=self.root,
        ):
            self.store.delivery(oid, "pending")
            self.refresh()

    def backup(self):
        target = filedialog.asksaveasfilename(
            parent=self.root,
            title="Сохранить копию базы",
            defaultextension=".sqlite3",
            filetypes=[("База SQLite", "*.sqlite3")],
        )
        if target:
            self.submit("backup", target)

    def append_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", f"{datetime.now():%H:%M:%S}  {text}\n")
        if int(self.log.index("end-1c").split(".")[0]) > 500:
            self.log.delete("1.0", "101.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def poll(self):
        while True:
            try:
                action = self.actions.get_nowait()
            except Empty:
                break
            if action == "show":
                self.root.deiconify()
                self.root.lift()
                self.refresh()
            elif action == "exit":
                self.exit()
        for future in list(self.pending):
            if future.done():
                self.pending.remove(future)
                try:
                    result = future.result()
                    self.status.set(result)
                    self.append_log(result)
                except Exception as error:
                    self.status.set(str(error))
                    self.append_log(str(error))
                    messagebox.showerror("PaintWatch", str(error), parent=self.root)
        while True:
            try:
                kind, text = self.worker.events.get_nowait()
            except Empty:
                break
            if kind == "refresh":
                self.refresh()
            else:
                self.status.set(text)
                self.append_log(text)
                if kind == "error":
                    self.store.configure({"monitoring": 0})
                    self.refresh()
        if not self.closing:
            self.root.after(250, self.poll)

    def periodic_refresh(self):
        if not self.closing:
            if self.root.state() not in ("withdrawn", "iconic"):
                self.refresh()
            self.root.after(5000, self.periodic_refresh)

    def create_tray(self):
        if sys.platform != "win32":
            return
        try:
            import pystray
            from PIL import Image, ImageDraw

            image = Image.new("RGB", (64, 64), "#2563eb")
            ImageDraw.Draw(image).line(
                [(12, 18), (12, 46), (52, 46), (52, 18), (32, 37), (12, 18)],
                fill="white",
                width=5,
            )
            self.tray = pystray.Icon(
                "PaintWatch",
                image,
                "PaintWatch",
                menu=pystray.Menu(
                    pystray.MenuItem(
                        "Открыть", lambda *_: self.actions.put("show"), default=True
                    ),
                    pystray.MenuItem("Выход", lambda *_: self.actions.put("exit")),
                ),
            )
            self.tray.run_detached()
        except Exception:
            self.tray = None

    def hide(self):
        if self.tray:
            self.root.withdraw()
        else:
            self.exit()

    def exit(self):
        if self.closing:
            return
        self.closing = True
        self.status.set("Завершение работы и сохранение профилей браузера…")
        self.worker.stop()

        def finish():
            if self.worker.thread.is_alive():
                self.root.after(200, finish)
                return
            if self.tray:
                self.tray.stop()
            self.root.destroy()

        finish()

    def run(self, minimized=False):
        self.create_tray()
        self.worker.start()
        if minimized and self.tray:
            self.root.withdraw()
        self.poll()
        self.periodic_refresh()
        self.root.mainloop()


class ProductDialog:
    def __init__(self, window, product=None):
        self.window, self.product = window, product
        self.root = tk.Toplevel(window.root)
        self.root.title("Изменить товар" if product else "Добавить товары")
        self.root.geometry("740x650")
        self.root.transient(window.root)
        self.root.grab_set()
        outer = ttk.Frame(self.root, padding=18)
        outer.pack(fill="both", expand=True)
        self.name = tk.StringVar(value=product["name"] if product else "")
        self.market = tk.StringVar(value="Ozon")
        self.tag = tk.StringVar(
            value=product["tag"] if product else window.store.tags()[0]["name"]
        )
        self.threshold = tk.StringVar(
            value=f"{product['custom_threshold'] / 100:.2f}"
            if product and product["custom_threshold"] is not None
            else ""
        )
        self.color = tk.StringVar(value=product["color"] if product else "")
        self.volume = tk.StringVar(value=product["volume"] if product else "")
        self.pack = tk.StringVar(value=product["pack"] if product else "")
        if not product:
            ttk.Label(
                outer,
                text="Прямые ссылки или числовые артикулы — до 1000, по одному на строку",
            ).pack(anchor="w")
            self.urls = tk.Text(outer, height=7, wrap="word")
            self.urls.pack(fill="x", pady=8)
            self.clipboard = ClipboardActions(self.urls)
            self.paste_button = ttk.Button(
                outer, text="Вставить из буфера", command=self.clipboard.paste
            )
            self.paste_button.pack(anchor="w", pady=(0, 6))
            self.urls.bind("<Map>", lambda _: self.urls.focus_set())
            ttk.Label(outer, text="Площадка для числовых артикулов:").pack(anchor="w")
            ttk.Combobox(
                outer,
                textvariable=self.market,
                values=["Ozon", "Wildberries"],
                state="readonly",
            ).pack(anchor="w", pady=6)
        else:
            ttk.Label(outer, text=product["url"], wraplength=680).pack(
                anchor="w", pady=8
            )
        fields = [
            ("Название / название пакета (можно оставить пустым)", self.name),
            ("Индивидуальный порог, ₽ (пусто — порог тега)", self.threshold),
        ]
        if product:
            fields += [
                ("Цвет (уточнение владельца)", self.color),
                ("Объём (уточнение владельца)", self.volume),
                ("Упаковка (уточнение владельца)", self.pack),
            ]
        for label, variable in fields:
            ttk.Label(outer, text=label).pack(anchor="w", pady=(8, 2))
            entry = ttk.Entry(outer, textvariable=variable, width=70)
            ClipboardActions(entry)
            entry.pack(fill="x")
        ttk.Label(outer, text="Тег").pack(anchor="w", pady=(10, 2))
        ttk.Combobox(
            outer,
            textvariable=self.tag,
            values=[t["name"] for t in window.store.tags()],
            state="readonly",
            width=30,
        ).pack(anchor="w")
        self.hint = tk.StringVar()
        self.tag.trace_add("write", lambda *_: self.tag_hint())
        self.tag_hint()
        ttk.Label(
            outer, textvariable=self.hint, wraplength=670, style="Muted.TLabel"
        ).pack(anchor="w", pady=8)
        ttk.Button(
            outer,
            text="Сохранить" if product else "Проверить список и добавить",
            style="Primary.TButton",
            command=self.save,
        ).pack(anchor="e", pady=12)

    def tag_hint(self):
        tag = next(t for t in self.window.store.tags() if t["name"] == self.tag.get())
        self.hint.set(
            f"Порог тега {rub(tag['threshold'])} за весь товар. По тегу {can_count(tag['name'])} шт. Уведомление при цене строго ниже порога."
        )

    def save(self):
        try:
            threshold = (
                money(self.threshold.get()) if self.threshold.get().strip() else None
            )
            if self.product:
                self.window.store.edit(
                    self.product["id"],
                    self.name.get().strip() or self.product["article"],
                    self.tag.get(),
                    threshold,
                    self.color.get().strip(),
                    self.volume.get().strip(),
                    self.pack.get().strip(),
                )
            else:
                refs = parse_batch(
                    self.urls.get("1.0", "end"), MARKETS[self.market.get()]
                )
                preview = "\n".join(
                    f"{r.market.upper()}: {r.article}" for r in refs[:15]
                )
                if len(refs) > 15:
                    preview += f"\n… и ещё {len(refs) - 15}"
                if not messagebox.askyesno(
                    "Подтвердить добавление",
                    f"Добавить {len(refs)} карточек?\n{preview}\n\nДубликаты пропускаются. Цены и характеристики будут проверены после запуска мониторинга.",
                    parent=self.root,
                ):
                    return
                count = self.window.store.add(
                    refs, self.name.get().strip(), self.tag.get(), threshold
                )
                self.window.status.set(
                    f"Добавлено {count} из {len(refs)} карточек; дубликаты пропущены"
                )
            self.window.refresh()
            self.root.destroy()
        except ValueError as error:
            messagebox.showerror("Товар", str(error), parent=self.root)
