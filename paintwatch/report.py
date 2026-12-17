"""Compact owner report. System counters are sampled only on request."""

import time

import psutil


def number(value):
    return f"{value:,.1f}".rstrip("0").rstrip(".").replace(",", " ").replace(".", ",")


def plural(count, one, few, many):
    if count % 1:
        return few
    if 11 <= count % 100 <= 14:
        return many
    return one if count % 10 == 1 else few if 2 <= count % 10 <= 4 else many


def uptime(seconds):
    minutes = max(0, int(seconds)) // 60
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = []
    if days:
        parts.append(f"{days} {plural(days, 'день', 'дня', 'дней')}")
    if hours:
        parts.append(f"{hours} {plural(hours, 'час', 'часа', 'часов')}")
    if minutes and not days:
        parts.append(f"{minutes} {plural(minutes, 'минута', 'минуты', 'минут')}")
    return " ".join(parts) or "меньше минуты"


def cycle_time(seconds):
    if seconds is None:
        return "нет данных"
    if seconds < 60:
        return "меньше минуты"
    minutes = (seconds + 30) // 60
    return f"~{minutes} {plural(minutes, 'минута', 'минуты', 'минут')}"


def vm_stats():
    cpu = ram = chrome = "нет данных"
    try:
        cpu = f"{psutil.cpu_percent(interval=0.2):.0f}%"
        memory = psutil.virtual_memory()
        used = (memory.total - memory.available) / 2**30
        ram = f"{number(used)}/{number(memory.total / 2**30)} ГБ"
    except (OSError, psutil.Error):
        pass
    try:
        rss = 0
        for proc in psutil.process_iter(["name"]):
            if (proc.info["name"] or "").lower() in ("chrome.exe", "chrome"):
                try:
                    rss += proc.memory_info().rss
                except psutil.NoSuchProcess:
                    continue
        chrome = f"{number(rss / 2**30)} ГБ"
    except (OSError, psutil.Error):
        pass
    return cpu, ram, chrome


def status_report(store, bridge, elapsed):
    status = bridge.status() if bridge else {}
    perf = status.get("performance", {})
    running = store.setting("monitoring", "0") == "1"
    manual = status.get("manual", 0)
    heading = "🟢 Мониторинг работает" if running else "⏸ Мониторинг остановлен"
    if manual and not running:
        heading = "🔄 Разовая проверка · расписание выключено"
    if (
        (running or manual)
        and elapsed > 90
        and not status.get("active")
        and store.setting("collector", "extension") == "extension"
        and time.time() - store.monitor_last_seen() > 90
        and store.has_enabled_products()
    ):
        heading = "🟠 Нет связи с расширением Chrome"
    # A check in progress masks the previous status in the UI, so count the
    # last recorded state directly. Disabled items stay in the catalog total.
    with store.db() as db:
        counts = {
            row["market"]: row
            for row in db.execute("""
            SELECT market, COUNT(*) total,
                   SUM(enabled=1 AND issue<>'') errors,
                   SUM(enabled=1 AND status='Товар закончился') sold
              FROM products GROUP BY market
        """)
        }
    total = sum(row["total"] for row in counts.values())
    lines = [
        heading,
        "",
        f"📦 Товаров — {number(total)}",
        f"🔄 Активных проверок — {status.get('active', 0)}/{store.parallelism()}",
        f"⏳ В очереди — {number(status.get('eligible', 0))}",
    ]
    if manual:
        lines.append(f"Разовый обход · осталось {number(manual)}")
    for market, title in (("wb", "🟣 Wildberries"), ("ozon", "🔵 Ozon")):
        stats = perf.get("by_market", {}).get(market, {})
        rate = stats.get("per_minute")
        average = stats.get("average_seconds")
        speed = (
            "нет данных"
            if rate is None
            else f"{number(rate)} {plural(rate, 'карточка', 'карточки', 'карточек')}/мин"
        )
        duration = "нет данных" if average is None else f"{number(average)} с"
        if market in status.get("paused_markets", []):
            title += " · пауза"
        row = counts.get(market, {"errors": 0, "sold": 0})
        lines.extend(
            [
                "",
                title,
                f"Скорость — {speed}",
                f"Среднее время — {duration}",
                f"Ошибок — {number(row['errors'])}",
                f"Закончилось — {number(row['sold'])}",
            ]
        )
    cpu, ram, chrome = vm_stats()
    overall = f"{number(perf['per_minute'])}/мин" if perf else "нет данных"
    lines.extend(
        [
            "",
            "💻 Ресурсы ВМ",
            f"Процессор — {cpu}",
            f"ОЗУ — {ram}",
            f"Chrome — {chrome}",
            "",
            f"📈 Общая скорость — {overall}",
            f"Полный обход — {cycle_time(perf.get('estimated_cycle_seconds'))}",
            f"Без перезапуска — {uptime(elapsed)}",
        ]
    )
    return "\n".join(lines)
