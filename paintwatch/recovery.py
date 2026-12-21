"""Owner-only connection notices and opt-in recovery of a dedicated Chrome window."""

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
import sys
import time

import psutil

from .platform import chrome_windows
from .telegram import TelegramError


ALERT_AFTER = 90
RESTART_AFTER = 120
CLOSE_GRACE = 15
RESTART_COOLDOWN = 900


class ExtensionLink:
    """Only an authenticated bridge request counts as a heartbeat."""

    def __init__(self):
        self.contact = None
        self.watching_since = None
        self.last_sample = None

    def sample(self, now, expected):
        # Give the extension a fresh grace period after sleep or a long VM freeze.
        if not expected:
            self.watching_since = None
        elif self.watching_since is None or now - self.last_sample > 35:
            self.watching_since = now
        self.last_sample = now

    def silence(self, now):
        if self.watching_since is None:
            return 0
        return max(0, now - max(self.watching_since, self.contact or 0))

    def online(self, now):
        return self.contact is not None and 0 <= now - self.contact < 15

    async def notify(self, store, api, owner, fingerprint):
        now = time.monotonic()
        offline = self.silence(now) >= ALERT_AFTER
        if not offline and not self.online(now):
            return
        key = f"link_alert_{fingerprint}_{owner}"
        retry = key + ("_down_retry" if offline else "_up_retry")
        state = store.settings(
            {key: 0, retry: 0, "extension_seen": 0, "notify_extension": 1}
        )
        if state["notify_extension"] != "1":
            if state[key] != "0":
                store.configure({key: 0})
            return
        # No disconnect before the first successful pairing. On app restart
        # require a real fresh contact before reporting restoration.
        if offline and not (self.contact is not None or int(state["extension_seen"])):
            return
        previous = int(state[key])
        wall = int(time.time())
        if bool(previous) == offline or int(state[retry]) > wall:
            return
        if offline:
            if not store.needs_chrome(require_autostart=False):
                return
            since = wall - int(self.silence(now))
            text = "🔴 PaintWatch · потеряна связь с расширением Chrome\nНет ответа 90 секунд или дольше."
        else:
            since = 0
            minutes, seconds = divmod(max(0, wall - previous), 60)
            text = f"🟢 PaintWatch · связь с расширением Chrome восстановлена\nБез связи — {minutes} мин {seconds} с."
        # Persist the transition first. A lost sendMessage acknowledgement
        # must not spray duplicate alerts on each poll or application restart.
        store.configure({key: since, retry: 0})
        try:
            await api.send(owner, text)
        except TelegramError as error:
            if not error.uncertain:
                store.configure({key: previous, retry: wall + max(1, error.delay)})
            raise


@dataclass(frozen=True)
class ChromeTarget:
    window: int
    pid: int
    created: float

    @staticmethod
    def current():
        windows = list(chrome_windows())
        if len(windows) != 1:
            return None
        hwnd, pid, path = windows[0]
        if (
            not Path(path.lower())
            .as_posix()
            .endswith("/google/chrome/application/chrome.exe")
        ):
            return None
        process = psutil.Process(pid)
        if process.username() != psutil.Process().username():
            return None
        user = ctypes.WinDLL("user32", use_last_error=True)
        title = ctypes.create_unicode_buffer(512)
        user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user.GetWindowTextW(hwnd, title, len(title))
        if not title.value.startswith("PaintWatch — браузер для проверок"):
            return None
        return ChromeTarget(hwnd, pid, process.create_time())

    def request_close(self):
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        if not user.PostMessageW(self.window, 0x0010, 0, 0):  # WM_CLOSE
            raise ctypes.WinError(ctypes.get_last_error())

    def close_if_hung(self):
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.IsHungAppWindow.argtypes = [wintypes.HWND]
        process = psutil.Process(self.pid)
        if process.create_time() != self.created or not user.IsHungAppWindow(
            self.window
        ):
            return False
        # Never terminate the whole chrome.exe process family by name.
        process.kill()
        return True


class ChromeRecovery:
    """Remember one positively identified window only while the option is enabled."""

    def __init__(self):
        self.bound = None
        self.closing_since = None
        self.attempted = False
        self.next_allowed = 0

    def tick(self, store, link, stopped):
        now = time.monotonic()
        expected = store.needs_chrome(require_autostart=False)
        link.sample(now, expected)
        if sys.platform != "win32":
            return
        enabled = (
            expected
            and store.setting("restart_chrome", "0") == "1"
            and store.needs_chrome()
        )
        if not enabled or link.online(now):
            self.attempted = False
            self.closing_since = None
            self.bound = ChromeTarget.current() if enabled else None
            return
        if link.silence(now) < RESTART_AFTER:
            self.closing_since = None
            return
        force = self.closing_since is not None
        if force:
            if now - self.closing_since < CLOSE_GRACE:
                return
            self.closing_since = None
        elif self.attempted or now < self.next_allowed:
            return
        self.attempted = True
        if not self.bound or ChromeTarget.current() != self.bound:
            return "Перезапуск пропущен. Нужна одна вкладка-заглушка PaintWatch на переднем плане в единственном окне Chrome"
        if (
            not store.needs_chrome()
            or store.setting("restart_chrome") != "1"
            or stopped.is_set()
            or link.silence(time.monotonic()) < RESTART_AFTER
        ):
            return
        if force:
            if self.bound.close_if_hung():
                return (
                    "Закрыт зависший процесс выделенного Chrome. Ожидается автозапуск"
                )
            return "Chrome отвечает Windows. Принудительное завершение отменено"
        self.next_allowed = now + RESTART_COOLDOWN
        self.bound.request_close()
        self.closing_since = now
        return "Нет связи с расширением 2 минуты. Запрошено закрытие рабочего окна Chrome для перезапуска"
