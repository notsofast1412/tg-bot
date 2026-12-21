"""Read-only, private deals for verified members of the configured Telegram group."""

from collections import OrderedDict
import re
import time

from .domain import (
    CURRENT_PRICE_STATUSES,
    can_count,
    can_price,
    display_time,
    parse_ref,
    rub,
)
from .telegram import TelegramError


PAGE_SIZE = 6
FRESH_SECONDS = 900
DENIED = "Скидки доступны участникам группы. Откройте закреплённую ссылку или отправьте /join в группе."
UNVERIFIED = "Не удалось проверить участие в группе. Повторите позже или обратитесь к администратору."


def page(store, requested, now):
    # Read the effective threshold now. The historical notification flag
    # and the old price retained after a failed check are not sufficient.
    with store.db() as db:
        rows = db.execute(
            """SELECT p.name, p.article, p.url, p.price, p.tag, p.last_success, p.market
               FROM products p JOIN tags t ON t.name=p.tag
               WHERE p.enabled=1 AND p.failures=0 AND p.issue=''
                 AND p.status IN (?,?,?) AND p.last_success BETWEEN ? AND ?
                 AND p.price>0 AND p.price<COALESCE(p.custom_threshold,t.threshold)
               ORDER BY p.id DESC""",
            (*CURRENT_PRICE_STATUSES, now - FRESH_SECONDS, now),
        ).fetchall()
    count = len(rows)
    pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
    number = min(pages, max(1, requested))
    start = (number - 1) * PAGE_SIZE
    text = (
        f"🔥 Скидки · {count}   |   {number}/{pages}\nЦены за последние 15 минут · МСК"
    )
    entities = []
    if not count:
        text = "Пока нет подтверждённых цен ниже порога за последние 15 минут."
    for item in rows[start : start + PAGE_SIZE]:
        name = " ".join(item["name"].split())[:95].strip() or item["article"]
        price = rub(item["price"])
        if can_count(item["tag"]) > 1:
            price += "  ·  " + rub(can_price(item["price"], item["tag"])) + "/шт."
        label = "🟣 WB" if item["market"] == "wb" else "🔵 Ozon"
        text += f"\n\n{label}  ·  "
        # Telegram uses UTF-16 code units for entity positions, including emoji.
        entities.append(
            {
                "type": "text_link",
                "offset": len(text.encode("utf-16-le")) // 2,
                "length": len(name.encode("utf-16-le")) // 2,
                "url": parse_ref(item["url"]).url,
            }
        )
        text += f"{name}\n{price}  ·  {display_time(item['last_success'])[11:16]}"
    buttons = []
    if number > 1:
        buttons.append({"text": "‹ Назад", "callback_data": f"deals:{number - 1}"})
    buttons.append({"text": "Обновить", "callback_data": f"deals:{number}"})
    if number < pages:
        buttons.append({"text": "Далее ›", "callback_data": f"deals:{number + 1}"})
    return text, entities, {"inline_keyboard": [buttons]}


class Deals:
    def __init__(self, store):
        self.store = store
        self.recent = OrderedDict()

    def limited(self, key, interval):
        now = time.monotonic()
        if key in self.recent and now - self.recent[key] < interval:
            return True
        self.recent[key] = now
        self.recent.move_to_end(key)
        if len(self.recent) > 1024:
            self.recent.popitem(last=False)
        return False

    def registered(self, group, uid):
        with self.store.db() as db:
            return (
                db.execute(
                    "SELECT 1 FROM telegram_deals_members WHERE bot=? AND chat_id=? AND user_id=?",
                    (group.bot, group.chat_id(), uid),
                ).fetchone()
                is not None
            )

    async def allowed(self, api, group, uid, register):
        if not group.configured() or (not register and not self.registered(group, uid)):
            return False
        # Do not trust usernames, a forwarded deep link, or a cached group roster.
        member = await api.call(
            "getChatMember", {"chat_id": group.chat_id(), "user_id": uid}
        )
        user = member.get("user") if isinstance(member, dict) else None
        if (
            not isinstance(user, dict)
            or type(user.get("id")) is not int
            or user["id"] != uid
            or user.get("is_bot") is not False
        ):
            raise TelegramError(UNVERIFIED)
        if not group.configured():
            return False
        active = group.active(member)
        with self.store.db() as db:
            key = (group.bot, group.chat_id(), uid)
            if not active:
                db.execute(
                    "DELETE FROM telegram_deals_members WHERE bot=? AND chat_id=? AND user_id=?",
                    key,
                )
            elif register:
                db.execute(
                    "INSERT OR IGNORE INTO telegram_deals_members VALUES(?,?,?)", key
                )
        return active

    async def handle(self, api, group, update):
        query = update.get("callback_query")
        message = (query or update).get("message", {})
        sender = (query or message).get("from", {})
        chat = message.get("chat", {})
        uid = sender.get("id")
        private = chat.get("type") == "private" and chat.get("id") == uid
        if (
            type(uid) is not int
            or uid <= 0
            or sender.get("is_bot")
            or message.get("sender_chat")
            or message.get("forward_origin")
            or message.get("is_automatic_forward")
        ):
            return False
        requested = 1
        if query:
            match = re.fullmatch(r"deals:([1-9][0-9]{0,6})", query.get("data", ""))
            if (
                not match
                or not private
                or not query.get("id")
                or not message.get("message_id")
            ):
                return True
            requested = int(match[1])
            command = "page"
            target = ""
        else:
            text = message.get("text", "").strip()
            if text == "🏷 Скидки":
                text = "/deals"
            parts = text.split()
            if not parts:
                return False
            command, _, target = parts[0].lower().partition("@")
            if command == "/start" and parts[1:] == ["deals"]:
                command = "/start deals"
            elif command == "/start" and len(parts) == 1 and uid != group.owner():
                command = "/deals"
            if command not in (
                "/join",
                "/start deals",
                "/deals",
                "/discounts",
                "/deals_link",
            ):
                return False
        join = command == "/join"
        if join:
            if (
                chat.get("type") not in ("group", "supergroup")
                or chat.get("id") != group.chat_id()
            ):
                return True
        elif not private:
            return True
        if command == "/deals_link" and uid != group.owner():
            return True
        try:
            if (
                target
                and target != (await group.identity(api)).get("username", "").lower()
            ):
                return True
            if self.limited(
                (group.bot, group.chat_id(), uid, command), 0.65 if query else 2
            ):
                if query:
                    await api.call(
                        "answerCallbackQuery", {"callback_query_id": query["id"]}
                    )
                return True
            if command == "/deals_link":
                name = group.username(await group.identity(api))
                if name and group.configured():
                    await api.send(
                        uid,
                        "Закрепите эту ссылку в группе. Участники получат скидки в личке после нажатия «Старт».\n\nhttps://t.me/"
                        + name
                        + "?start=deals",
                    )
                else:
                    await api.send(uid, "Проверьте ID группы и имя бота в Telegram.")
                return True
            try:
                allowed = await self.allowed(
                    api, group, uid, join or command == "/start deals"
                )
                denial = DENIED
            except TelegramError:
                allowed = False
                denial = UNVERIFIED
            if join:
                return True  # Never answer in the group, even on errors.
            if not allowed:
                if query:
                    await api.call(
                        "answerCallbackQuery",
                        {
                            "callback_query_id": query["id"],
                            "text": denial,
                            "show_alert": True,
                        },
                    )
                else:
                    await api.send(uid, denial)
                return True
            text, entities, markup = page(self.store, requested, int(time.time()))
            if query:
                same = (
                    message.get("text") == text
                    and message.get("entities", []) == entities
                    and message.get("reply_markup") == markup
                )
                await api.call(
                    "answerCallbackQuery",
                    {
                        "callback_query_id": query["id"],
                        **({"text": "Список актуален"} if same else {}),
                    },
                )
                if not same and group.configured():
                    await api.call(
                        "editMessageText",
                        {
                            "chat_id": uid,
                            "message_id": message["message_id"],
                            "text": text,
                            "entities": entities,
                            "link_preview_options": {"is_disabled": True},
                            "reply_markup": markup,
                        },
                    )
            elif group.configured():
                await api.send(
                    uid,
                    text,
                    entities=entities,
                    reply_markup=markup,
                    protect_content=True,
                )
        except TelegramError:
            # A member blocking the bot must not stall the owner command/alert loop.
            pass
        return True
