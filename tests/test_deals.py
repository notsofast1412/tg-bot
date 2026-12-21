import json
import tempfile
import time
import unittest

import httpx

from paintwatch.control import TelegramControl
from paintwatch.deals import DENIED, UNVERIFIED, page
from paintwatch.domain import PriceError, Snapshot, display_time, parse_ref
from paintwatch.platform import SecretStore
from paintwatch.store import Store
from paintwatch.telegram import Telegram


class DealsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(folder.name)
        self.store.configure(
            {"owner_id": 123, "chat_id": -1001, "telegram_offset_fixture": 1}
        )
        self.control = TelegramControl(self.store, SecretStore(folder.name))
        self.api = Telegram(
            "123456:" + "Z" * 30,
            httpx.AsyncClient(transport=httpx.MockTransport(self.answer)),
        )
        self.addAsyncCleanup(self.api.close)
        self.requests = []
        self.status = "member"
        self.uid = 456
        self.now = int(time.time())
        self.add(1)
        self.group = self.control.group_mentions("fixture")

    def add(self, n, price=210000, age=0, threshold=None):
        ref = parse_ref(str(n), "wb" if n % 2 else "ozon")
        self.store.add([ref], "", "#6arton", threshold)
        self.store.record(
            n, Snapshot(ref, f"Краска 🎨 {n}", price), 300, now=self.now - age
        )
        return ref

    def answer(self, request):
        method = request.url.path.split("/")[-1]
        body = json.loads(request.content)
        self.requests.append((method, body))
        if method == "getUpdates":
            self.assertIn("callback_query", body["allowed_updates"])
            result = [{**self.update, "update_id": body["offset"]}]
        elif method == "getMe":
            result = {"id": 999, "username": "FixtureBot", "is_bot": True}
        elif method == "getChatMember":
            self.assertEqual(body["chat_id"], -1001)
            if self.status == "error":
                return httpx.Response(403, json={"ok": False, "error_code": 403})
            result = {"user": {"id": self.uid, "is_bot": False}, "status": self.status}
        else:
            self.assertIn(
                method, ("sendMessage", "editMessageText", "answerCallbackQuery")
            )
            result = True
        return httpx.Response(200, json={"ok": True, "result": result})

    async def send(self, command, chat=None, uid=456, **extra):
        self.requests.clear()
        sender = {"id": uid, "is_bot": False}
        message = {
            "chat": {"id": chat or uid, "type": "supergroup" if chat else "private"},
            "message_id": 21,
            **extra,
        }
        if command.startswith("deals:"):
            self.update = {
                "callback_query": {
                    "from": sender,
                    "data": command,
                    "message": message,
                    "id": "query",
                }
            }
        else:
            self.update = {"message": {**message, "from": sender, "text": command}}
        await self.control.poll(self.api, "fixture")

    def calls(self, method="sendMessage"):
        return [body for name, body in self.requests if name == method]

    async def test_silent_join_persists_and_does_not_grant_owner_commands(self):
        await self.send("/join@FixtureBot", chat=-1001)
        self.assertFalse(self.calls())
        self.assertTrue(self.control.deals.registered(self.group, 456))
        self.control = TelegramControl(self.store, self.control.vault)
        await self.send("/start")
        self.assertEqual(self.calls()[0]["chat_id"], 456)
        self.assertIn("Краска", self.calls()[0]["text"])
        self.assertTrue(self.calls()[0]["protect_content"])
        for text in ["/run", "/products", "/deals_link", "/threshold 1 250"]:
            await self.send(text)
            self.assertFalse(self.calls())
        self.assertEqual(self.store.setting("monitoring", "0"), "0")
        self.assertEqual(self.store.product(1)["threshold"], 220000)
        await self.send("/deals", chat=-1001)
        self.assertFalse(self.calls())
        self.store.configure({"chat_id": -2001})
        await self.send("/deals")
        self.assertEqual(self.calls()[0]["text"], DENIED)

    async def test_pinned_link_and_read_only_pagination_recheck_membership(self):
        await self.send("/deals_link", uid=123)
        self.assertIn("https://t.me/FixtureBot?start=deals", self.calls()[0]["text"])
        for n in range(2, 8):
            self.add(n)
        await self.send("/start deals")
        (result,) = self.calls()
        self.assertEqual(len(result["entities"]), 6)
        self.assertIn("1/2", result["text"])
        self.assertEqual(
            result["reply_markup"]["inline_keyboard"][0][-1]["callback_data"], "deals:2"
        )
        await self.send("deals:2")
        self.assertEqual(len(self.calls("getChatMember")), 1)
        self.assertEqual(len(self.calls("answerCallbackQuery")), 1)
        self.assertFalse(self.calls())
        (edit,) = self.calls("editMessageText")
        self.assertEqual(edit["message_id"], 21)
        self.assertEqual(edit["chat_id"], 456)
        self.assertIn("2/2", edit["text"])
        self.assertEqual(len(edit["entities"]), 1)
        self.status = "kicked"
        self.control.deals.recent.clear()
        await self.send("deals:1")
        self.assertFalse(self.calls("editMessageText"))
        self.assertTrue(self.calls("answerCallbackQuery")[0]["show_alert"])
        self.assertFalse(self.control.deals.registered(self.group, 456))

    async def test_ignores_outside_anonymous_forwarded_and_misdirected_commands(self):
        for chat, extra in [
            (-2002, {}),
            (-1001, {"sender_chat": {"id": -1001}}),
            (-1001, {"forward_origin": {"type": "user"}}),
            (None, {}),
        ]:
            await self.send("/join", chat=chat, **extra)
            self.assertFalse(self.calls())
            self.assertFalse(self.calls("getChatMember"))
        await self.send("/join@OtherBot", chat=-1001)
        self.assertFalse(self.control.deals.registered(self.group, 456))
        await self.send("/deals")
        self.assertEqual(self.calls()[0]["text"], DENIED)
        await self.send("deals:1", chat=-1001)
        self.assertFalse(self.calls("editMessageText"))

    async def test_link_alone_or_invalid_membership_never_discloses_prices(self):
        for uid, status, reply in [
            (456, "left", DENIED),
            (456, "error", UNVERIFIED),
            (457, "member", UNVERIFIED),
            (456, "restricted", UNVERIFIED),
        ]:
            self.control.deals.recent.clear()
            self.status, self.uid = status, uid
            await self.send("/start deals")
            self.assertEqual(self.calls()[0]["text"], reply)
            self.assertFalse(self.control.deals.registered(self.group, 456))

    async def test_membership_event_revokes_registration_and_repeat_is_throttled(self):
        await self.send("/start deals")
        await self.send("/deals")
        self.assertEqual(len(self.calls("getChatMember")), 1)
        await self.send("/deals")
        self.assertFalse(self.calls())
        self.group.observe(
            {
                "chat_member": {
                    "chat": {"id": -1001},
                    "new_chat_member": {"user": {"id": 456}, "status": "left"},
                }
            }
        )
        self.assertFalse(self.control.deals.registered(self.group, 456))

    def test_threshold_availability_and_can_price(self):
        self.add(2, price=220000)
        self.add(3, threshold=209999)
        self.add(4, price=250000, threshold=250001, age=900)
        self.add(5, age=-60)  # Invalid future timestamp
        self.add(6)
        self.store.enable(6, False)
        sold = self.add(7)
        self.store.record(
            7, Snapshot(sold, "", None, available=False), 300, now=self.now
        )
        failed = self.add(8)
        self.store.record(
            8, Snapshot(failed, "", None, issue="Ошибка"), 300, now=self.now
        )
        text, entities, _ = page(self.store, 50, self.now)
        self.assertEqual(len(entities), 2)
        self.assertIn("350.00 ₽/шт.", text)
        self.assertIn("416.67 ₽/шт.", text)
        self.assertNotIn("2 200.00", text)
        for entity, n in zip(entities, [4, 1]):
            start = entity["offset"] * 2
            self.assertEqual(
                text.encode("utf-16-le")[start : start + entity["length"] * 2].decode(
                    "utf-16-le"
                ),
                f"Краска 🎨 {n}",
            )
            self.assertEqual(
                entity["url"], parse_ref(str(n), "ozon" if n == 4 else "wb").url
            )

    async def test_older_discounts_shown_until_new_result_on_refresh(self):
        ref = self.add(2, age=2 * 86400)
        await self.send("/start deals")
        (original,) = self.calls()
        self.assertEqual(len(original["entities"]), 2)
        self.assertIn(display_time(self.now - 2 * 86400), original["text"])
        self.assertNotIn("15 минут", original["text"])
        self.store.record(2, Snapshot(ref, "", 220000), 300, now=self.now)
        await self.send(
            "deals:1",
            text=original["text"],
            entities=original["entities"],
            reply_markup=original["reply_markup"],
        )
        (edit,) = self.calls("editMessageText")
        self.assertEqual(len(edit["entities"]), 1)
        self.assertIn("Краска 🎨 1", edit["text"])
        self.assertNotIn("Краска 🎨 2", edit["text"])

    def test_no_age_cutoff_and_recheck_errors_hide_retained_price(self):
        ref = self.add(2, age=901)
        later = self.now + 86400
        self.assertEqual(len(page(self.store, 1, later)[1]), 2)
        self.store.failure(2, PriceError("Timeout"), 300, now=later)
        self.assertEqual(self.store.product(2)["price"], 210000)
        self.assertEqual(len(page(self.store, 1, later)[1]), 1)
        self.store.edit_tag("#6arton", 210000)
        text, entities, _ = page(self.store, 1, later)
        self.assertEqual(entities, [])
        self.assertNotIn("15 минут", text)
        self.store.edit_tag("#6arton", 220000)
        self.assertEqual(len(page(self.store, 1, later)[1]), 1)
        self.store.record(2, Snapshot(ref, "", 190000), 300, now=later)
        text, entities, _ = page(self.store, 1, later)
        self.assertEqual(len(entities), 2)
        self.assertIn("1 900.00 ₽", text)
