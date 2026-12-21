import asyncio
from contextlib import suppress
from concurrent.futures import Future
from queue import Empty, Queue
import sys
import threading
import time

import psutil

from .browser import BrowserCollector
from .control import TelegramControl
from .domain import PriceError
from .platform import chrome_window_open, open_normal_browser
from .recovery import ChromeRecovery
from .telegram import Telegram, TelegramError, deliver


VERIFICATION_SITES = {
    "ozon": ("Ozon", "https://www.ozon.ru/"),
    "wb": ("WB", "https://www.wildberries.ru/"),
}


class Worker:
    def __init__(self, store, vault, bridge=None):
        self.store = store
        self.vault = vault
        self.bridge = bridge
        self.recovery = ChromeRecovery()
        self.next_chrome_check = 0.0
        self.chrome_missing_since = None
        self.next_chrome_launch = 0.0
        self.commands = Queue()
        self.events = Queue()
        self.stop_requested = threading.Event()
        self.thread = threading.Thread(
            target=self._thread, name="PaintWatch worker", daemon=False
        )

    def start(self):
        self.thread.start()

    def submit(self, command, value=None):
        future = Future()
        self.commands.put((command, value, future))
        return future

    def stop(self):
        self.stop_requested.set()

    def _thread(self):
        try:
            asyncio.run(self.run())
        except Exception as error:
            self.events.put(
                (
                    "error",
                    f"Фоновая работа остановлена ({type(error).__name__}). Перезапустите приложение",
                )
            )

    async def command(self, collector, command, value):
        if command in ("open_site", "resume_site"):
            if value not in VERIFICATION_SITES:
                raise ValueError("Неизвестная площадка")
            label, url = VERIFICATION_SITES[value]
            if command == "open_site":
                open_normal_browser(url)
                return f"Открыт сайт {label}. После проверки нажмите «Прошёл {label}»"
            count = self.store.resume_market_after_verification(value)
            return f"Проверка на {label} подтверждена. Карточек для повторной проверки — {count}"
        if command == "open":
            p = self.store.product(value)
            if not p:
                raise ValueError("Товар удалён")
            if self.store.setting("collector", "extension") == "playwright":
                await collector.open(p)
            else:
                open_normal_browser(p["url"])
            return f"Открыта карточка {p['article']}"
        if command in ("diagnose", "test"):
            token = self.vault.read()
            chat_id = self.store.setting("chat_id")
            if not token or not chat_id:
                raise ValueError("Сохраните токен и ID группы в настройках")
            api = Telegram(token, store=self.store)
            try:
                result = await api.diagnose(chat_id)
                if command == "test":
                    await api.send(
                        chat_id,
                        "✅ PaintWatch: тестовая отправка из Windows-приложения. История цен и очередь не менялись.",
                    )
                    result = "Тестовое сообщение отправлено. Проверьте группу"
                return result
            finally:
                await api.close()
        if command == "backup":
            return f"Резервная копия: {self.store.backup(value)}"
        raise ValueError("Неизвестная команда")

    def check_chrome(self):
        if sys.platform != "win32" or not self.bridge or self.stop_requested.is_set():
            return
        now = time.monotonic()
        if now < self.next_chrome_check:
            return
        self.next_chrome_check = now + 5
        if not self.store.needs_chrome():
            self.chrome_missing_since = None
            return
        try:
            if chrome_window_open():
                self.chrome_missing_since = None
                return
            if self.chrome_missing_since is None:
                self.chrome_missing_since = now
                return
            if now - self.chrome_missing_since < 10 or now < self.next_chrome_launch:
                return
            # Recheck the user's stop switch before starting a separate process.
            if self.stop_requested.is_set() or not self.store.needs_chrome():
                return
            self.next_chrome_launch = now + 60
            open_normal_browser("about:blank")
            self.events.put(
                (
                    "status",
                    "Окно Chrome было закрыто. PaintWatch запустил Google Chrome",
                )
            )
        except (OSError, RuntimeError) as error:
            self.next_chrome_check = now + 60
            self.events.put(
                ("status", f"Автозапуск Chrome: {error}. Повтор через минуту")
            )

    async def run(self):
        collector = BrowserCollector(self.store.directory, self.store)
        self.store.recover()
        control = asyncio.create_task(
            TelegramControl(self.store, self.vault, self.bridge).run()
        )
        try:
            if self.bridge:
                self.bridge.start()
            next_recovery = 0.0
            while not self.stop_requested.is_set():
                try:
                    command, value, future = self.commands.get_nowait()
                except Empty:
                    pass
                else:
                    try:
                        future.set_result(await self.command(collector, command, value))
                    except (
                        PriceError,
                        TelegramError,
                        ValueError,
                        RuntimeError,
                    ) as error:
                        future.set_exception(ValueError(str(error)))
                    except Exception as error:
                        future.set_exception(
                            ValueError(
                                f"Не удалось выполнить действие ({type(error).__name__})"
                            )
                        )
                if self.bridge and time.monotonic() >= next_recovery:
                    recovered = self.bridge.recover_expired()
                    if recovered:
                        self.events.put(
                            ("status", f"Освобождено зависших проверок — {recovered}")
                        )
                    try:
                        note = self.recovery.tick(
                            self.store, self.bridge.link, self.stop_requested
                        )
                        if note:
                            self.events.put(("status", note))
                    except (OSError, RuntimeError, psutil.Error) as error:
                        self.events.put(
                            (
                                "status",
                                f"Не удалось проверить окно Chrome ({type(error).__name__})",
                            )
                        )
                    next_recovery = time.monotonic() + 5
                self.check_chrome()
                settings = self.store.settings(
                    {
                        "interval": "600",
                        "monitoring": "0",
                        "collector": "extension",
                        "last_backup": "0",
                    }
                )
                if (
                    settings["monitoring"] == "1"
                    and settings["collector"] == "playwright"
                ):
                    interval = max(0, int(settings["interval"]))
                    for p in self.store.products():
                        if (
                            self.stop_requested.is_set()
                            or self.store.setting("monitoring", "0") != "1"
                        ):
                            break
                        now = time.time()
                        if (
                            not p["enabled"]
                            or p["next_check"] > now
                            or int(self.store.setting(f"cooldown_{p['market']}", "0"))
                            > now
                        ):
                            continue
                        self.events.put(("status", f"Проверка: {p['name']}"))
                        try:
                            if p["market"] == "wb":
                                raise PriceError(
                                    "Для цены с WB Кошельком используйте расширение обычного браузера"
                                )
                            snapshot = await collector.fetch(p)
                            self.store.record(p["id"], snapshot, interval)
                        except PriceError as error:
                            self.store.failure(p["id"], error, interval)
                            if error.code in ("access", "rate_limit"):
                                self.store.cooldown(
                                    p["market"],
                                    int(time.time()) + max(60, error.retry_after),
                                    error.code,
                                )
                        except Exception as error:
                            self.store.failure(
                                p["id"],
                                PriceError(
                                    f"Не удалось обработать ответ ({type(error).__name__})"
                                ),
                                interval,
                            )
                        self.events.put(("refresh", ""))
                        # A queued user command takes precedence over the next product.
                        if not self.commands.empty():
                            break
                if (
                    not self.stop_requested.is_set()
                    and self.store.setting("monitoring", "0") == "1"
                ):
                    await deliver(self.store, self.vault)
                if time.time() - int(settings["last_backup"]) >= 86400:
                    self.store.backup()
                    self.store.configure({"last_backup": int(time.time())})
                await asyncio.sleep(0.5)
        finally:
            control.cancel()
            with suppress(asyncio.CancelledError):
                await control
            await collector.close()
            if self.bridge:
                self.bridge.close()
            while not self.commands.empty():
                _, _, future = self.commands.get_nowait()
                if not future.done():
                    future.set_exception(ValueError("Приложение закрыто"))
