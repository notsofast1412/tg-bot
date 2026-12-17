"""Low-frequency sampling and the shared WB/Ozon admission limit."""

from collections import deque
from dataclasses import dataclass
import time

import psutil


@dataclass(frozen=True)
class Resources:
    cpu: float | None = None
    total: int | None = None
    free: int | None = None
    chrome: int | None = None


class ResourceSampler:
    def __init__(self):
        self.primed = False

    def read(self):
        try:
            cpu = psutil.cpu_percent(interval=None)
            memory = psutil.virtual_memory()
        except (OSError, psutil.Error):
            self.primed = False
            return Resources()
        # The first non-blocking call has no previous sample to compare with.
        cpu = cpu if self.primed else None
        self.primed = True
        chrome = 0
        try:
            for process in psutil.process_iter(["name"]):
                if (process.info["name"] or "").lower() in ("chrome.exe", "chrome"):
                    try:
                        chrome += process.memory_info().rss
                    except psutil.NoSuchProcess:
                        continue
        except (OSError, psutil.Error):
            chrome = None
        return Resources(cpu, memory.total, memory.available, chrome)


def resource_summary(data, uptime):
    def gib(value):
        return f"{value / 2**30:.1f}".replace(".", ",") if value is not None else "—"

    cpu = f"{data.cpu:.0f}%" if data.cpu is not None else "—"
    used = (
        data.total - data.free
        if data.total is not None and data.free is not None
        else None
    )
    hours, seconds = divmod(uptime, 3600)
    return (
        f"ЦП {cpu}  ·  ОЗУ {gib(used)} / {gib(data.total)} ГБ"
        f"  ·  Chrome ≈ {gib(data.chrome)} ГБ  ·  PaintWatch {hours} ч {seconds // 60} мин"
    )


class Limits:
    """Mutable state is only touched under the browser bridge lock."""

    def __init__(self):
        self.config = None
        self.samples = deque(maxlen=3)
        self.resources = Resources()
        self.last_change = 0
        self.last_rate = None
        self.idle_since = None
        self.stalled = False
        self.reclaimed = 0
        self.started = time.monotonic()

    def capacity(self, settings):
        maximum = max(1, min(32, int(settings["parallelism"])))
        auto = settings["auto_parallelism"] == "1"
        if (maximum, auto) != self.config:
            self.config = (maximum, auto)
            self.current = min(12, maximum) if auto else maximum
            self.reason = "Старт" if auto else "Ручной режим"
            self.last_rate = None
            self.last_change = time.monotonic()
            self.samples.clear()
        return self.current

    def update(self, data, *, now, eligible, active, recent):
        maximum, auto = self.config
        self.resources = data
        if not active and eligible:
            if self.idle_since is None:
                self.idle_since = now
            self.stalled = now - self.idle_since >= 90
        else:
            self.progress()
        if not auto:
            return
        if data.cpu is None or data.free is None or not data.total:
            self.samples.clear()
            self.reason = "Ожидание замера нагрузки"
            return
        if not active and not eligible:
            self.samples.clear()
            self.last_rate = None
            self.reason = "Нет доступных заданий"
            return
        self.samples.append(data)
        if len(self.samples) < 3 or now - self.last_change < 15:
            return
        self.last_change = now
        cpu = sum(s.cpu for s in self.samples) / len(self.samples)
        free = min(s.free / s.total for s in self.samples)
        # Compare equally long windows only while there is a real backlog.
        successes = sum(s[1] for s in recent)
        rate = successes if eligible and active and len(recent) >= 3 else None
        slow = self.last_rate and rate is not None and rate < 0.75 * self.last_rate
        self.last_rate = rate
        if free < 0.15 or cpu > 90 or slow:
            self.current = max(1, self.current - (2 if self.current > 8 else 1))
            self.reason = (
                "Мало памяти"
                if free < 0.15
                else "Высокая загрузка ЦП"
                if cpu > 90
                else "Снизился темп"
            )
        elif (
            cpu < 75
            and free >= 0.25
            and rate
            and successes >= 0.8 * len(recent)
            and self.current < maximum
        ):
            self.current += 1
            self.reason = "Есть запас ресурсов"
        else:
            self.reason = "Лимит сохранён"

    def progress(self):
        self.idle_since = None
        self.stalled = False
