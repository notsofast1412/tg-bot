import asyncio
import hashlib
import re
import time
import httpx

from .domain import CURRENT_PRICE_STATUSES, can_count, can_price, display_time, rub


class TelegramError(Exception):
    def __init__(self, message, *, uncertain=False, delay=300):
        super().__init__(message)
        self.uncertain = uncertain
        self.delay = delay


class Telegram:
    def __init__(self, token, client=None, *, store=None):
        if not re.fullmatch(r"\d{5,15}:[A-Za-z0-9_-]{25,}", token):
            raise ValueError("Токен бота имеет неверный формат")
        self.token = token
        self.store = store
        self.client = client or httpx.AsyncClient(timeout=20)

    async def call(self, method, params=None):
        try:
            response = await self.client.post(
                f"https://api.telegram.org/bot{self.token}/{method}", json=params or {}
            )
            data = response.json()
            if not isinstance(data, dict) or (data.get("ok") and "result" not in data):
                raise ValueError("Invalid Telegram response")
        except (httpx.HTTPError, ValueError):
            raise TelegramError(
                "Ответ Telegram не получен. Для отправки проверьте группу перед повтором",
                uncertain=method == "sendMessage",
            ) from None
        if not data.get("ok"):
            code = data.get("error_code", response.status_code)
            if method == "getUpdates" and code == 409:
                raise TelegramError(
                    "Управление ЛС недоступно (409): проверьте webhook или другой запущенный экземпляр бота",
                    delay=60,
                )
            delay = data.get("parameters", {}).get("retry_after", 300)
            raise TelegramError(
                f"Telegram отклонил запрос (код {code}). Проверьте токен, ID группы и права бота",
                delay=max(1, int(delay)),
            )
        return data["result"]

    async def diagnose(self, chat_id):
        me = await self.call("getMe")
        chat = await self.call("getChat", {"chat_id": chat_id})
        if chat.get("type") not in ("group", "supergroup"):
            raise TelegramError("Укажите ID группы, а не личного чата или канала")
        member = await self.call(
            "getChatMember", {"chat_id": chat_id, "user_id": me["id"]}
        )
        if (
            member.get("status") in ("left", "kicked")
            or member.get("can_send_messages") is False
        ):
            raise TelegramError("Бот не может писать в выбранную группу")
        return f"Связь проверена: @{me.get('username', 'бот')}, группа «{chat.get('title', '')}»"

    async def send(
        self, chat_id, text, reply_markup=None, *, entities=None, protect_content=False
    ):
        if self.store is not None and re.fullmatch(r"-\d+", str(chat_id)):
            fingerprint = hashlib.sha256(self.token.encode()).hexdigest()[:16]
            key = f"telegram_group_send_{fingerprint}_{chat_id}"
            now = time.time()
            with self.store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT value FROM settings WHERE key=?", (key,)
                ).fetchone()
                when = max(now, float(row[0]) if row else now)
                db.execute(
                    "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(when + 3.2)),
                )
            if when > now:
                await asyncio.sleep(when - now)
        return await self.call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text[:4000],
                **({"protect_content": True} if protect_content else {}),
                "link_preview_options": {"is_disabled": True},
                **({"reply_markup": reply_markup} if reply_markup is not None else {}),
                **({"entities": entities} if entities is not None else {}),
            },
        )

    async def close(self):
        await self.client.aclose()


def bold_lines(text, prefixes):
    """Telegram counts offsets in UTF-16 code units, even for emoji."""
    entities = []
    offset = 0
    for line in text.split("\n"):
        size = len(line.encode("utf-16-le")) // 2
        if line.startswith(prefixes):
            entities.append({"type": "bold", "offset": offset, "length": size})
        offset += size + 1
    return entities


def notification(event):
    market = (
        "Ozon — цена по карте"
        if event["market"] == "ozon"
        else "Wildberries — по WB Карте (с WB Кошельком)"
    )
    previous = event.get("previous_price")
    change = (
        f"Ранее: {rub(previous)} · Снижение: {rub(previous - event['current_price'])}\n"
        if previous is not None
        else ""
    )
    title = "🔻 Цена снизилась ещё!" if previous is not None else "🔻 Цена ниже порога!"
    price, tag = event["current_price"], event["tag"]
    count = can_count(tag)
    pack = f"Набор {count} шт. — {rub(price)}\n" if count > 1 else ""
    name = " ".join(event["name"].split())[:250]
    return (
        f"{title}\n\n{name}\n{market}\n\n"
        f"💰 За баллончик — {rub(can_price(price, tag))}\n"
        f"{pack}{change}Порог — {rub(event['threshold'])}\n"
        f"{tag}  ·  {display_time(event['last_success'])}\n"
        f"Событие №{event['id']}\n\n{event['url']}"
    )


async def deliver(store, vault):
    events = store.queue(states=("pending", "blocked"), due_at=int(time.time()))
    if not events:
        return
    chat_id = store.setting("chat_id")
    if not chat_id:
        return
    api = None
    try:
        for event in reversed(events):
            if (
                not event["enabled"]
                or not event["below"]
                or event["generation"] != event["current_generation"]
                or event["threshold"] != event["current_threshold"]
            ):
                store.delivery(event["id"], "cancelled", "Условие больше не действует")
                continue
            if (
                not event["last_success"]
                or event["current_status"] not in CURRENT_PRICE_STATUSES
                or event["current_failures"] != 0
                or time.time() - event["last_success"] > 900
            ):
                continue
            if api is None:
                try:
                    token = vault.read()
                    if not token:
                        return
                    api = Telegram(token, store=store)
                except (ValueError, RuntimeError):
                    return
            try:
                # Failure before sendMessage is safe to retry.
                await api.call("getMe")
            except TelegramError as error:
                store.delivery(event["id"], "pending", str(error), error.delay)
                break
            event = store.claim_notification(event["id"])
            if event is None:
                continue
            try:
                message = notification(event)
                await api.send(
                    chat_id, message, entities=bold_lines(message, ("🔻", "💰"))
                )
            except TelegramError as error:
                store.delivery(
                    event["id"],
                    "uncertain" if error.uncertain else "blocked",
                    str(error),
                    error.delay,
                )
                break
            else:
                store.delivery(event["id"], "sent")
            # Stay well below Telegram's group message rate.
            import asyncio

            await asyncio.sleep(3)
            break
    finally:
        if api is not None:
            await api.close()
