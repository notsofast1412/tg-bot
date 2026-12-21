import asyncio
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from paintwatch.bridge import BrowserBridge
from paintwatch.control import BUTTONS, COMMANDS, KEYBOARD, TelegramControl
from paintwatch.domain import PriceError, Snapshot, parse_ref
from paintwatch.platform import SecretStore
from paintwatch.store import Store
from paintwatch.telegram import TelegramError


class ControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.store.configure({"owner_id": 123, "telegram_offset_fixture": 1})
        self.bridge = BrowserBridge(self.store, "fixture")
        self.control = TelegramControl(
            self.store, SecretStore(self.temp.name), self.bridge
        )
        self.api = AsyncMock()

    def tearDown(self):
        self.temp.cleanup()

    def update(self, n, text, uid=123, chat_type="private", chat_id=None):
        return {
            "update_id": n,
            "message": {
                "from": {"id": uid},
                "chat": {"id": uid if chat_id is None else chat_id, "type": chat_type},
                "text": text,
            },
        }

    async def test_only_owner_private_messages_control_state_and_updates_are_not_replayed(
        self,
    ):
        self.api.call.return_value = [
            self.update(1, "/run", uid=456),
            self.update(2, "/run", chat_type="supergroup", chat_id=-1001),
            self.update(3, "/run", chat_id=456),
        ]
        await self.control.poll(self.api, "fixture")
        self.assertEqual(self.store.setting("monitoring", "0"), "0")
        self.api.send.assert_not_awaited()
        self.api.call.return_value = [self.update(4, "/run")]
        await self.control.poll(self.api, "fixture")
        self.assertEqual(self.store.setting("monitoring"), "1")
        self.api.send.assert_awaited_once()
        self.store.configure({"monitoring": 0})
        restored = TelegramControl(self.store, SecretStore(self.temp.name))
        await restored.poll(self.api, "fixture")
        self.assertEqual(self.store.setting("monitoring"), "0")
        self.assertEqual(self.api.send.await_count, 1)

    async def test_id_discovery_does_not_expose_data_or_grant_access(self):
        self.store.configure({"owner_id": ""})
        self.api.call.return_value = [
            self.update(1, "/id", uid=456),
            self.update(2, "/status", uid=456),
        ]
        await self.control.poll(self.api, "fixture")
        self.api.send.assert_awaited_once()
        self.assertEqual(self.api.send.call_args.args[0], 456)
        self.assertIn("456", self.api.send.call_args.args[1])
        self.assertEqual(self.store.setting("owner_id"), "")

    async def test_first_start_discards_backlog_and_send_failure_never_reexecutes_command(
        self,
    ):
        self.api.call.return_value = [self.update(50, "/run")]
        await self.control.poll(self.api, "newbot")
        self.assertEqual(self.store.setting("telegram_offset_newbot"), "51")
        self.assertEqual(self.store.setting("monitoring", "0"), "0")
        self.api.call.return_value = [self.update(51, "/run")]
        self.api.send.side_effect = TelegramError("Lost reply", uncertain=True)
        with self.assertRaises(TelegramError):
            await self.control.poll(self.api, "newbot")
        self.store.configure({"monitoring": 0})
        await self.control.poll(self.api, "newbot")
        self.assertEqual(self.store.setting("monitoring"), "0")
        self.assertEqual(self.api.send.await_count, 1)

    async def test_add_delete_confirmation_threshold_and_product_commands(self):
        result = self.control.execute(
            "/add #arton https://www.ozon.ru/product/196525150/ https://www.wildberries.ru/catalog/29220564/detail.aspx"
        )
        self.assertIn("Добавлено 2", result)
        p = self.store.products()[0]
        pid = p["id"]
        self.assertIn("ID", self.control.execute("/help"))
        self.assertIn(str(pid), self.control.execute("/products"))
        self.control.execute(f"/threshold {pid} 350.50")
        self.assertEqual(self.store.product(pid)["threshold"], 35050)
        self.control.execute(f"/pause {pid}")
        self.assertFalse(self.store.product(pid)["enabled"])
        self.control.execute(f"/resume {pid}")
        self.assertTrue(self.store.product(pid)["enabled"])
        self.assertIn("confirm", self.control.execute(f"/delete {pid}"))
        self.assertIsNotNone(self.store.product(pid))
        self.control.execute(f"/delete {pid} confirm")
        self.assertIsNone(self.store.product(pid))
        self.assertIn(
            "Добавлено 0",
            self.control.execute("/add #arton https://www.ozon.ru/product/196525150/"),
        )
        with self.assertRaises(ValueError):
            self.control.execute("/add #bad https://www.ozon.ru/product/1/")

    async def test_custom_tag_and_manual_scan_commands_do_not_start_periodic_monitoring(
        self,
    ):
        self.control.execute("/tag #testpaint 270")
        self.control.execute("/add #testpaint https://www.ozon.ru/product/1/")
        self.assertEqual(self.store.products()[0]["threshold"], 27000)
        self.assertIn("1", self.control.execute("/scan"))
        self.assertTrue(self.bridge.status()["monitoring"])
        self.assertEqual(self.store.setting("monitoring", "0"), "0")
        self.assertIn("осталось 1", self.control.execute("/status"))
        self.control.execute("/stop")
        self.assertFalse(self.bridge.status()["monitoring"])

    async def test_keyboard_matches_actions_and_only_owner_gets_it(self):
        self.api.call.return_value = [
            self.update(1, "🔎 Проверить все", uid=456),
            self.update(2, "📊 Статус"),
        ]
        await self.control.poll(self.api, "fixture")
        self.api.send.assert_awaited_once()
        self.assertEqual(self.api.send.call_args.args[0], 123)
        self.assertEqual(self.api.send.call_args.kwargs["reply_markup"], KEYBOARD)
        labels = [button["text"] for row in KEYBOARD["keyboard"] for button in row]
        self.assertEqual(labels, list(BUTTONS))
        self.assertIn("/tag", self.control.execute("➕ Добавить тег"))
        self.assertIn("/add", self.control.execute("➕ Добавить товар"))
        self.assertIn("/products", self.control.execute("🗑 Удалить товар"))
        self.assertIn("#arton", self.control.execute("🏷 Теги"))
        self.control.execute("▶️ Запустить")
        self.assertEqual(self.store.setting("monitoring"), "1")
        self.control.execute("⏸ Остановить")
        self.assertEqual(self.store.setting("monitoring"), "0")

    async def test_menu_updates_once_per_version_owner_and_bot_with_private_chat_scope(
        self,
    ):
        await self.control.refresh_menu(self.api, "fixture")
        await self.control.refresh_menu(self.api, "fixture")
        self.assertEqual(self.api.call.await_count, 3)
        calls = self.api.call.call_args_list
        for call in calls[:2]:
            self.assertEqual(call.args[0], "setMyCommands")
            self.assertEqual(call.args[1]["scope"], {"type": "chat", "chat_id": 123})
            self.assertEqual(call.args[1]["commands"], COMMANDS)
        self.assertIn("scan", {c["command"] for c in COMMANDS})
        self.assertIn("tag", {c["command"] for c in COMMANDS})
        self.assertEqual(calls[2].args[0], "setChatMenuButton")
        self.api.send.assert_awaited_once()
        self.assertEqual(self.api.send.call_args.kwargs["reply_markup"], KEYBOARD)
        self.store.configure({"owner_id": 456})
        await self.control.refresh_menu(self.api, "fixture")
        self.assertEqual(self.api.send.call_args.args[0], 456)

    async def test_menu_is_not_published_without_owner_and_failure_can_retry(self):
        self.store.configure({"owner_id": ""})
        await self.control.refresh_menu(self.api, "fixture")
        self.api.call.assert_not_awaited()
        self.store.configure({"owner_id": 123})
        self.api.call.side_effect = TelegramError("Rejected", delay=1)
        with self.assertRaises(TelegramError):
            await self.control.refresh_menu(self.api, "fixture")
        self.assertEqual(self.store.setting("telegram_menu_fixture"), "")
        self.api.call.side_effect = None
        await self.control.refresh_menu(self.api, "fixture")
        self.api.send.assert_awaited_once()

    async def test_optional_menu_failure_does_not_delay_commands_or_alerts(self):
        self.control.vault.save("123456789:" + "A" * 35)
        self.control.poll = AsyncMock()
        self.control.alert = AsyncMock()
        self.control.refresh_menu = AsyncMock(
            side_effect=TelegramError("Menu unavailable", delay=73)
        )
        pauses = []

        async def pause(delay):
            pauses.append(delay)
            if len(pauses) == 2:
                raise asyncio.CancelledError

        with (
            patch("paintwatch.control.Telegram", return_value=self.api),
            patch("asyncio.sleep", side_effect=pause),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await self.control.run()
        self.assertEqual(pauses, [2, 2])
        self.assertEqual(self.control.poll.await_count, 2)
        self.assertEqual(self.control.alert.await_count, 2)
        self.control.refresh_menu.assert_awaited_once()
        self.api.close.assert_awaited_once()

    async def test_interval_and_parallel_changes_keep_market_cooldown(self):
        self.control.execute("/add #arton https://www.ozon.ru/product/1/")
        self.control.execute("/run")
        self.control.execute("/interval 0")
        self.control.execute("/parallel 8")
        self.assertEqual(self.store.interval(), 0)
        self.assertEqual(self.store.parallelism(), 8)
        self.store.cooldown("ozon", int(time.time()) + 1200, "rate_limit")
        self.control.execute("/check all")
        self.assertIsNone(self.bridge.job())
        with self.assertRaises(ValueError):
            self.control.execute(f"/verified {self.store.products()[0]['id']}")
        self.assertIn("Активных проверок — 0/8", self.control.execute("/status"))
        for command in ("/interval -1", "/parallel 0", "/parallel 33"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.control.execute(command)

    def seed_card_errors(self, count):
        self.store.add(
            [parse_ref(str(n), "ozon") for n in range(1, count + 1)], "", "#arton"
        )
        with self.store.db() as db:
            db.execute(
                "UPDATE products SET issue='Нет цены', failures=1, status='Ошибка'"
            )

    async def test_status_reports_price_and_stock_counts_separately(self):
        self.bridge.timing({"market": "wb"}, True, sold_out=True)
        self.bridge.timing({"market": "ozon"}, True)
        self.bridge.timing({"market": "ozon"}, False)
        text = self.control.execute("/details")
        self.assertIn("WB · цен 0 · закончились 1 · сбоев 0", text)
        self.assertIn("Ozon · цен 1 · закончились 0 · сбоев 1", text)

    async def test_status_button_breaks_down_current_problems(self):
        self.assertIn(
            "Проблем: 0 · WB: 0 · Ozon: 0 · Служебные: 0",
            self.control.execute("/details"),
        )
        self.seed_card_errors(5)
        self.store.enable(1, False)
        self.store.record(
            2, Snapshot(parse_ref("2", "ozon"), "Paint", None, available=False), 0
        )
        self.store.add([parse_ref("23", "wb")], "WB краска", "#arton")
        self.store.failure(self.store.products()[0]["id"], PriceError("Нет цены"), 0)
        self.store.configure({"monitoring": 1})
        self.api.call.return_value = [self.update(1, "📊 Статус")]
        with patch("time.time", return_value=self.control.started + 91):
            await self.control.poll(self.api, "fixture")
            self.assertIn(
                "Проблем: 5 · WB: 1 · Ozon: 3 · Служебные: 1",
                self.control.execute("/details"),
            )
        result = self.api.send.call_args.args[1]
        wb, ozon = result.split("🔵 Ozon")
        self.assertIn("Ошибок — 1\nЗакончилось — 0", wb)
        self.assertIn("Ошибок — 3\nЗакончилось — 1", ozon)
        self.assertTrue(self.api.send.call_args.kwargs["entities"])

    async def test_events_button_reports_market_totals_and_examples_independently(self):
        self.seed_card_errors(12)
        self.store.add([parse_ref("23", "wb")], "WB краска", "#arton")
        pid = self.store.products()[0]["id"]
        self.store.failure(pid, PriceError("Ошибка WB"), 0)
        self.api.call.return_value = [self.update(1, "📋 События")]
        await self.control.poll(self.api, "fixture")
        report = self.api.send.call_args.args[1]
        self.assertEqual(report, self.control.execute("/errors"))
        wb, ozon = report.split("\n\n")
        self.assertIn("WB · карточек с ошибками: 1", wb)
        self.assertIn("Ошибка WB", wb)
        self.assertIn("Ozon · карточек с ошибками: 12", ozon)
        self.assertEqual(ozon.count("Нет цены"), 4)
        self.store.enable(pid, False)
        self.assertIn("WB · карточек с ошибками: 0", self.control.execute("/events"))

    async def test_alerts_start_at_200_and_survive_restart_without_periodic_repeats(
        self,
    ):
        self.seed_card_errors(199)
        self.store.failure(1, PriceError("Повторная ошибка"), 0)
        await self.control.alert(self.api)
        self.api.send.assert_not_awaited()
        self.assertIn("199", self.control.execute("/errors"))
        self.store.add([parse_ref("200", "ozon")], "", "#arton")
        self.store.failure(200, PriceError("Нет цены"), 0)
        with patch("time.time", return_value=2000000000):
            await self.control.alert(self.api)
            await TelegramControl(self.store, SecretStore(self.temp.name)).alert(
                self.api
            )
        self.api.send.assert_awaited_once()
        owner, text = self.api.send.call_args.args
        self.assertEqual(owner, 123)
        self.assertIn("200", text)
        self.assertLess(len(text), 4000)
        with patch("time.time", return_value=2000001801):
            await self.control.alert(self.api)
        self.api.send.assert_awaited_once()
        self.store.enable(200, False)
        self.store.enable(200, True)
        await self.control.alert(self.api)
        self.api.send.assert_awaited_once()

    async def test_error_alert_steps_and_recovery_between_polls(self):
        self.seed_card_errors(450)

        async def observe(count):
            with self.store.db() as db:
                db.execute("UPDATE products SET enabled=(id<=?)", (count,))
            await self.control.alert(self.api)

        for count in (200, 201, 299, 300, 310, 200, 151, 300, 399, 400, 450):
            await observe(count)
        self.assertEqual(self.api.send.await_count, 3)
        for call, level in zip(self.api.send.await_args_list, (200, 300, 400)):
            self.assertIn(f"— {level}\n", call.args[1])

        # Hit 150 and return above 200 before the next Telegram poll.
        with self.store.db() as db:
            db.execute("UPDATE products SET enabled=0 WHERE id>150")
        self.control = TelegramControl(Store(self.temp.name), self.control.vault)
        await observe(399)
        self.assertEqual(self.api.send.await_count, 4)
        self.assertIn("— 399\n", self.api.send.await_args.args[1])
        await observe(400)
        self.assertEqual(self.api.send.await_count, 5)
        await observe(149)
        await observe(199)
        self.assertEqual(self.api.send.await_count, 5)
        await observe(200)
        self.assertEqual(self.api.send.await_count, 6)

    async def test_wb_and_ozon_have_independent_levels_recovery_and_examples(self):
        self.seed_card_errors(199)
        self.store.add([parse_ref(str(n), "wb") for n in range(1, 401)], "", "#arton")

        async def observe(count):
            with self.store.db() as db:
                db.execute(
                    "UPDATE products SET issue=CASE WHEN CAST(article AS INTEGER)<=? THEN 'Сбой WB' ELSE '' END WHERE market='wb'",
                    (count,),
                )
            await self.control.alert(self.api)

        for count in (50, 150, 199, 200, 201, 299, 300, 399, 400, 51, 200):
            await observe(count)
        messages = [call.args[1] for call in self.api.send.await_args_list]
        self.assertEqual(len(messages), 3)
        for message, count in zip(messages, (200, 300, 400)):
            self.assertIn(f"WB: карточек с ошибками — {count}", message)
            self.assertNotIn("OZON #", message)
        self.store.add([parse_ref("200", "ozon")], "", "#arton")
        pid = next(
            p["id"]
            for p in self.store.products()
            if p["market"] == "ozon" and p["article"] == "200"
        )
        self.store.failure(pid, PriceError("Нет цены"), 0)
        await observe(50)
        self.assertIn(
            "OZON: карточек с ошибками — 200", self.api.send.await_args.args[1]
        )
        self.assertNotIn("WB #", self.api.send.await_args.args[1])
        self.control = TelegramControl(Store(self.temp.name), self.control.vault)
        await observe(200)
        self.assertEqual(self.api.send.await_count, 5)
        self.assertIn("WB: карточек с ошибками — 200", self.api.send.await_args.args[1])

    async def test_upgrade_rearms_wb_already_at_fifty_and_updates_old_triggers(self):
        self.store.add([parse_ref(str(n), "wb") for n in range(1, 201)], "", "#arton")
        with patch.dict("paintwatch.store.CARD_ALERT_THRESHOLDS", {"wb": (50, 25)}):
            Store(self.temp.name)
        with self.store.db() as db:
            db.execute("DELETE FROM settings WHERE key='wb_alert_reset_threshold'")
            db.execute("UPDATE products SET issue='Сбой WB' WHERE id<=50")
            db.execute(
                "INSERT INTO card_error_alerts(owner,market,level) VALUES(123,'wb',250),(123,'ozon',300)"
            )
        Store(self.temp.name)
        with self.store.db() as db:
            levels = dict(db.execute("SELECT market,level FROM card_error_alerts"))
            self.assertEqual(levels, {"wb": 0, "ozon": 300})
            db.execute("UPDATE products SET issue='Сбой WB'")
        await self.control.alert(self.api)
        self.api.send.assert_awaited_once()
        with self.store.db() as db:
            db.execute("DELETE FROM products WHERE id>51")
            self.assertEqual(
                db.execute(
                    "SELECT level FROM card_error_alerts WHERE market='wb'"
                ).fetchone()[0],
                200,
            )
            db.execute("DELETE FROM products WHERE id=51")
            self.assertEqual(
                db.execute(
                    "SELECT level FROM card_error_alerts WHERE market='wb'"
                ).fetchone()[0],
                0,
            )

    async def test_sold_out_and_delivery_issues_do_not_count_toward_threshold(self):
        self.seed_card_errors(200)
        ref = parse_ref("1", "ozon")
        self.store.record(1, Snapshot(ref, "Paint", None, available=False), 0)
        with self.store.db() as db:
            db.execute(
                "INSERT INTO outbox(product_id,generation,price,threshold,created_at,state,error) VALUES(1,1,100,200,0,'uncertain','Сбой доставки')"
            )
        await self.control.alert(self.api)
        self.api.send.assert_not_awaited()
        self.assertEqual(len(self.control.problems()), 200)

    async def test_rejected_private_alert_retries_but_lost_response_is_not_blindly_retried(
        self,
    ):
        self.seed_card_errors(200)
        self.api.send.side_effect = TelegramError("Rejected", delay=90)
        with patch("time.time", return_value=2000000000):
            with self.assertRaises(TelegramError):
                await self.control.alert(self.api)
        self.api.send.side_effect = None
        with patch("time.time", return_value=2000000089):
            await self.control.alert(self.api)
        self.assertEqual(self.api.send.await_count, 1)
        with patch("time.time", return_value=2000000090):
            await self.control.alert(self.api)
        self.assertEqual(self.api.send.await_count, 2)
        with self.store.db() as db:
            db.execute("UPDATE products SET enabled=0 WHERE id>150")
            db.execute("UPDATE products SET enabled=1")
        self.api.send.side_effect = TelegramError("Lost", uncertain=True)
        with patch("time.time", return_value=2000000100):
            with self.assertRaises(TelegramError):
                await self.control.alert(self.api)
        with patch("time.time", return_value=2000000161):
            await self.control.alert(self.api)
        self.assertEqual(self.api.send.await_count, 3)

    async def test_never_paired_extension_is_visible_on_demand_without_a_private_alert(
        self,
    ):
        self.store.add([parse_ref("1", "ozon")], "", "#arton")
        self.store.configure({"monitoring": 1})
        with patch("time.time", return_value=self.control.started + 91):
            await self.control.alert(self.api)
            self.assertIn(
                "не отвечает более 90 секунд", self.control.execute("/errors")
            )
        self.api.send.assert_not_awaited()

    async def test_control_task_is_cancellable_during_a_pending_telegram_request(self):
        vault = self.control.vault
        vault.save("123456789:" + "A" * 35)
        entered = asyncio.Event()

        async def stalled(*args):
            entered.set()
            await asyncio.Event().wait()

        self.api.call.side_effect = stalled
        with patch("paintwatch.control.Telegram", return_value=self.api):
            task = asyncio.create_task(self.control.run())
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.api.close.assert_awaited_once()
