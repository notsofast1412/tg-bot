import tempfile
import unittest
from unittest.mock import Mock, patch

import psutil

from paintwatch.control import TelegramControl
from paintwatch.domain import can_count, can_price, parse_ref, Snapshot, PriceError
from paintwatch.report import cycle_time, status_report, uptime, vm_stats
from paintwatch.store import Store
from paintwatch.telegram import notification, bold_lines


class UnitPriceTests(unittest.TestCase):
    def test_quantity_is_only_the_leading_integer_and_rounding_is_half_up(self):
        for tag, count in (
            ("#arton", 1),
            ("#6arton", 6),
            ("#2belazo", 2),
            ("#3trane", 3),
            ("#molotow400", 1),
            ("#12brand400", 12),
            ("#0unknown", 1),
            ("#02бренд", 2),
            ("6arton", 1),
            ("", 1),
        ):
            with self.subTest(tag=tag):
                self.assertEqual(can_count(tag), count)
        self.assertEqual(can_price(220000, "#6arton"), 36667)
        self.assertEqual(can_price(74999, "#2arton"), 37500)
        self.assertEqual(can_price(100000, "#3trane"), 33333)
        self.assertEqual(can_price(180000, "#molotow400"), 180000)
        self.assertIsNone(can_price(None, "#6jiggle"))

    def test_group_deals_and_products_keep_full_pack_threshold_and_price(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            ref = parse_ref("4321", "wb")
            store.add([ref], "🎨 Эмаль", "#6arton")
            store.record(1, Snapshot(ref, "🎨 Эмаль", 220000), 500)
            self.assertEqual(store.queue(), [])
            store.record(1, Snapshot(ref, "🎨 Эмаль", 219999), 500)
            event = store.claim_notification(store.queue()[0]["id"])
            text = notification(event)
            self.assertIn("За баллончик — 366.67 ₽", text)
            self.assertIn("Набор 6 шт. — 2 199.99 ₽", text)
            self.assertIn("Порог — 2 200.00 ₽", text)
            self.assertIn(
                "366.67 ₽/шт.", TelegramControl(store, None).execute("/products")
            )
            self.assertEqual(store.history(1)[0]["price"], 219999)
            store.failure(1, PriceError("Ошибка"), 0)
            self.assertNotIn(
                "366.67", TelegramControl(store, None).execute("/products")
            )
            raw = text.encode("utf-16-le")
            first, price = bold_lines(text, ("🔻", "💰"))
            self.assertEqual(first["offset"], 0)
            begin = price["offset"] * 2
            self.assertEqual(
                raw[begin : begin + 2 * price["length"]].decode("utf-16-le"),
                "💰 За баллончик — 366.67 ₽",
            )


class ReportTests(unittest.TestCase):
    def test_owner_layout_uses_measured_rates_and_current_catalog_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            store.configure({"monitoring": 1, "parallelism": 20})
            for market, count, errors, sold in (
                ("wb", 700, 12, 143),
                ("ozon", 680, 7, 64),
            ):
                store.add(
                    [parse_ref(str(n), market) for n in range(1, count + 1)],
                    "",
                    "#arton",
                )
                with store.db() as db:
                    db.execute(
                        "UPDATE products SET issue='Ошибка' WHERE market=? AND CAST(article AS INTEGER)<=?",
                        (market, errors),
                    )
                    db.execute(
                        "UPDATE products SET status='Товар закончился' WHERE market=? AND CAST(article AS INTEGER) BETWEEN ? AND ?",
                        (market, errors + 1, errors + sold),
                    )
            bridge = Mock()
            bridge.status.return_value = {
                "active": 16,
                "eligible": 347,
                "performance": {
                    "per_minute": 102.0,
                    "estimated_cycle_seconds": 690,
                    "by_market": {
                        "wb": {"per_minute": 54, "average_seconds": 3.2},
                        "ozon": {"per_minute": 48, "average_seconds": 4.1},
                    },
                },
            }
            with patch(
                "paintwatch.report.vm_stats", return_value=("78%", "5,2/8 ГБ", "3,8 ГБ")
            ):
                self.assertEqual(
                    status_report(store, bridge, 86 * 3600),
                    """🟢 Мониторинг работает

📦 Товаров — 1 380
🔄 Активных проверок — 16/20
⏳ В очереди — 347

🟣 Wildberries
Скорость — 54 карточки/мин
Среднее время — 3,2 с
Ошибок — 12
Закончилось — 143

🔵 Ozon
Скорость — 48 карточек/мин
Среднее время — 4,1 с
Ошибок — 7
Закончилось — 64

💻 Ресурсы ВМ
Процессор — 78%
ОЗУ — 5,2/8 ГБ
Chrome — 3,8 ГБ

📈 Общая скорость — 102/мин
Полный обход — ~12 минут
Без перезапуска — 3 дня 14 часов""",
                )

    def test_no_samples_no_counter_and_russian_plural_forms(self):
        self.assertEqual(uptime(0), "меньше минуты")
        self.assertEqual(uptime(65 * 60), "1 час 5 минут")
        self.assertEqual(uptime(11 * 86400 + 3600 * 21), "11 дней 21 час")
        self.assertEqual(cycle_time(60), "~1 минута")
        self.assertEqual(cycle_time(120), "~2 минуты")
        self.assertEqual(cycle_time(None), "нет данных")
        with (
            patch("paintwatch.report.psutil.cpu_percent", side_effect=OSError),
            patch(
                "paintwatch.report.psutil.process_iter",
                side_effect=psutil.AccessDenied(),
            ),
        ):
            self.assertEqual(vm_stats(), ("нет данных", "нет данных", "нет данных"))
        with tempfile.TemporaryDirectory() as tmp:
            with patch(
                "paintwatch.report.vm_stats",
                return_value=("нет данных", "нет данных", "нет данных"),
            ):
                text = status_report(Store(tmp), None, 0)
                self.assertIn("Мониторинг остановлен", text)
                self.assertIn("ОЗУ — нет данных", text)
                self.assertIn("Полный обход — нет данных", text)

    def test_resource_sample_counts_only_chrome(self):
        process = Mock(info={"name": "CHROME.EXE"})
        process.memory_info.return_value.rss = 2**31
        with (
            patch("paintwatch.report.psutil.cpu_percent", return_value=78),
            patch(
                "paintwatch.report.psutil.virtual_memory",
                return_value=Mock(total=8 * 2**30, available=3 * 2**30),
            ),
            patch(
                "paintwatch.report.psutil.process_iter",
                return_value=[process, Mock(info={"name": "not-chrome"})],
            ),
        ):
            self.assertEqual(vm_stats(), ("78%", "5/8 ГБ", "2 ГБ"))
