"""Authenticated loopback link to a user-installed browser extension."""

import hmac
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

from .domain import PriceError, Snapshot, parse_ref
from .parsers import parse_ozon
from .platform import ZephiumFinishedTabs, close_zephium_siblings, open_normal_browser


MONITOR_BROWSERS = {
    "auto": "Авто (любой подключённый)",
    "chrome": "Google Chrome",
    "zephium": "Zephium",
    "msedge": "Microsoft Edge",
}


class BridgeHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64


class BrowserBridge:
    def __init__(self, store, key, port=18765):
        self.store, self.key, self.port = store, key, port
        self.server = None
        self.thread = None
        self.lock = threading.Lock()
        self.seen_lock = threading.Lock()
        self.last_seen = {}
        self.started = time.time()
        self.sweep = None
        self.finished_tabs = ZephiumFinishedTabs()
        self.recent = deque(maxlen=4096)

    def touch(self, browser="legacy"):
        with self.seen_lock:
            now = time.monotonic()
            if browser not in self.last_seen or now - self.last_seen[browser] >= 10:
                seen = int(time.time())
                self.store.configure(
                    {"extension_seen": seen, f"extension_seen_{browser}": seen}
                )
                self.last_seen[browser] = now

    def timing(self, job, successful):
        now = time.time()
        created = job.get("created_at")
        duration = max(0, now - created) if type(created) in (int, float) else None
        self.recent.append((now, successful, duration))

    def status(self, browser=None):
        now = int(time.time())
        with self.store.db() as db:
            settings = self.store.settings(
                {
                    "monitoring": "0",
                    "monitor_browser": "auto",
                    "parallelism": "4",
                    "cooldown_ozon": "0",
                    "cooldown_wb": "0",
                },
                connection=db,
            )
            selected = settings["monitor_browser"]
            if browser is not None and selected not in ("auto", browser):
                return {
                    "ok": True,
                    "protocol": 2,
                    "wb_price_kind": "wb_wallet",
                    "availability_status": True,
                    "selected_browser": selected,
                    "browser_selected": False,
                    "monitoring": False,
                    "ready": 0,
                    "active": 0,
                    "parallelism": 0,
                    "manual": 0,
                }
            capacity = max(1, min(32, int(settings["parallelism"])))
            monitoring = settings["monitoring"] == "1"
            active = db.execute(
                "SELECT COUNT(*) FROM check_jobs WHERE expires>?", (now,)
            ).fetchone()[0]
            manual = db.execute("SELECT COUNT(*) FROM manual_checks").fetchone()[0]
            due = db.execute(
                "SELECT COUNT(*) FROM products WHERE enabled=1 AND next_check<=? AND id NOT IN (SELECT product_id FROM check_jobs)",
                (now,),
            ).fetchone()[0]
            ready = db.execute(
                "SELECT COUNT(*) FROM products WHERE enabled=1 AND ((? AND next_check<=?) OR id IN (SELECT product_id FROM manual_checks)) AND id NOT IN (SELECT product_id FROM check_jobs WHERE expires>?) AND ((market='ozon' AND ?<=?) OR (market='wb' AND ?<=?))",
                (
                    int(monitoring),
                    now,
                    now,
                    int(settings["cooldown_ozon"]),
                    now,
                    int(settings["cooldown_wb"]),
                    now,
                ),
            ).fetchone()[0]
            outstanding = db.execute("SELECT COUNT(*) FROM zephium_tabs").fetchone()[0]
            retained = (
                [row[0] for row in db.execute("SELECT marker FROM zephium_tabs")]
                if browser == "zephium"
                else None
            )
            coverage = db.execute(
                "SELECT COUNT(*) enabled,COALESCE(SUM(last_success IS NULL),0) unchecked,MIN(last_success) oldest FROM products WHERE enabled=1"
            ).fetchone()
        with self.lock:
            samples = [sample for sample in self.recent if sample[0] >= now - 300]
        durations = [sample[2] for sample in samples if sample[2] is not None]
        window = max(1, min(300, now - int(self.started)))
        successful = sum(sample[1] for sample in samples)
        average = sum(durations) / len(durations) if durations else None
        return {
            "ok": True,
            "protocol": 2,
            "wb_price_kind": "wb_wallet",
            "availability_status": True,
            "selected_browser": selected,
            "browser_selected": True,
            "zephium_desktop_tabs": True,
            "zephium_native_finish": True,
            "zephium_tab_limit": True,
            "zephium_sweep_ack": True,
            "zephium_outstanding": outstanding,
            **({"zephium_markers": retained} if retained is not None else {}),
            "monitoring": monitoring or manual > 0,
            "manual": manual,
            "parallelism": capacity,
            "active": active,
            "due": due,
            "ready": ready if active < capacity else 0,
            "performance": {
                "window_seconds": window,
                "completed": len(samples),
                "successful": successful,
                "per_minute": round(successful * 60 / window, 1),
                "average_seconds": round(average, 2) if average is not None else None,
                "estimated_cycle_seconds": round(
                    coverage["enabled"] * average / capacity
                )
                if average is not None
                else None,
                "unchecked": coverage["unchecked"],
                "oldest_success_age": max(0, now - coverage["oldest"])
                if coverage["oldest"] is not None
                else None,
            },
        }

    def job(
        self,
        client="local",
        slot=0,
        browser="legacy",
        desktop_tab=False,
    ):
        if not isinstance(client, str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,80}", client
        ):
            raise ValueError("Неверный клиент")
        if type(slot) is not int or not 0 <= slot < 32:
            raise ValueError("Неверный слот")
        with self.lock, self.store.session(immediate=True) as db:
            now = int(time.time())
            settings = self.store.settings(
                {
                    "interval": "600",
                    "monitoring": "0",
                    "monitor_browser": "auto",
                    "parallelism": "4",
                    "check_timeout": "20",
                    "cooldown_ozon": "0",
                    "cooldown_wb": "0",
                    "wb_dest": "-1257786",
                },
                connection=db,
            )
            if settings["monitor_browser"] not in ("auto", browser):
                return None
            interval = max(0, int(settings["interval"]))
            timeout = max(1, min(120, int(settings["check_timeout"])))
            expired = db.execute(
                "SELECT product_id,payload FROM check_jobs WHERE expires<=?", (now,)
            ).fetchall()
            for old in expired:
                request = self.store.manual_request(old["product_id"], connection=db)
                self.store.failure(
                    old["product_id"],
                    PriceError("Расширение не завершило проверку карточки"),
                    interval,
                    connection=db,
                )
                self.release(db, old["product_id"], request)
                self.timing(json.loads(old["payload"]), False)
            monitoring = settings["monitoring"] == "1"
            capacity = max(1, min(32, int(settings["parallelism"])))
            cooldowns = {m: int(settings[f"cooldown_{m}"]) for m in ("wb", "ozon")}
            if (
                slot >= capacity
                or db.execute("SELECT COUNT(*) FROM check_jobs").fetchone()[0]
                >= capacity
                or db.execute(
                    "SELECT 1 FROM check_jobs WHERE client=? AND slot=?",
                    (client, slot),
                ).fetchone()
            ):
                return None
            if browser == "zephium" and desktop_tab:
                if self.sweep and (
                    self.sweep["running"] or self.sweep["until"] > time.monotonic()
                ):
                    return None
            p = db.execute(
                "SELECT * FROM products WHERE enabled=1 AND ((? AND next_check<=?) OR id IN (SELECT product_id FROM manual_checks)) "
                "AND id NOT IN (SELECT product_id FROM check_jobs) "
                "AND ((market='ozon' AND ?<=?) OR (market='wb' AND ?<=?)) "
                "ORDER BY (id IN (SELECT product_id FROM manual_checks WHERE request LIKE 'single:%')) DESC,(id IN (SELECT product_id FROM manual_checks)) DESC,next_check,COALESCE((SELECT MAX(id) FROM checks WHERE product_id=products.id),0),id LIMIT 1",
                (
                    int(monitoring),
                    now,
                    cooldowns["ozon"],
                    now,
                    cooldowns["wb"],
                    now,
                ),
            ).fetchone()
            if not p:
                return None
            job = {
                k: p[k] for k in ("id", "market", "article", "variant", "url", "seller")
            }
            job.update(
                lease=secrets.token_urlsafe(24),
                expires=now + timeout + 15,
                timeout_ms=timeout * 1000,
                created_at=time.time(),
                price_kind="wb_wallet" if p["market"] == "wb" else "ozon_card",
                wb_dest=settings["wb_dest"],
            )
            if browser == "zephium" and desktop_tab:
                marker = f"{job['expires']}-{secrets.token_hex(16)}"
                db.execute("INSERT INTO zephium_tabs VALUES(?,?)", (marker, client))
                job["staging_url"] = (
                    f"http://127.0.0.1:{self.port}/zephium-tab#{marker}"
                )
            db.execute(
                "INSERT INTO check_jobs VALUES(?,?,?,?,?,?)",
                (
                    p["id"],
                    job["lease"],
                    job["expires"],
                    client,
                    slot,
                    json.dumps(job),
                ),
            )
            db.execute(
                "UPDATE products SET last_attempt=?,status=? WHERE id=?",
                (
                    now,
                    "Проверяется",
                    p["id"],
                ),
            )
            if "staging_url" in job:
                open_normal_browser(job["staging_url"], "zephium")
            return job

    def zephium_cleanup(self, client, token=None, phase=None):
        if not isinstance(client, str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,80}", client
        ):
            raise ValueError("Неверный клиент")
        with self.lock, self.store.db() as db:
            now = time.monotonic()
            if self.store.setting("monitor_browser", "auto") not in ("auto", "zephium"):
                raise RuntimeError("Для мониторинга выбран другой браузер")
            if db.execute(
                "SELECT 1 FROM check_jobs WHERE expires>?", (int(time.time()),)
            ).fetchone():
                raise RuntimeError("Дождитесь завершения проверок")
            if token is None:
                if self.sweep and (self.sweep["running"] or self.sweep["until"] > now):
                    if self.sweep["client"] != client or self.sweep["running"]:
                        raise RuntimeError("Очистка уже выполняется")
                else:
                    marker = secrets.token_hex(16)
                    url = f"http://127.0.0.1:{self.port}/zephium-keeper/{marker}"
                    open_normal_browser(url, "zephium")
                    self.sweep = {
                        "token": marker,
                        "client": client,
                        "url": url,
                        "until": now + 45,
                        "running": False,
                    }
                return {"url": self.sweep["url"], "token": self.sweep["token"]}
            state = self.sweep
            if (
                not state
                or state["until"] <= now
                or state["running"]
                or state["token"] != token
                or state["client"] != client
            ):
                raise RuntimeError("Запрос очистки устарел. Повторите очистку")
            if phase == "confirm":
                if not state.get("awaiting_confirmation"):
                    raise RuntimeError("Закрытие вкладок ещё не подтверждено")
                db.execute("DELETE FROM zephium_tabs WHERE client=?", (client,))
                self.sweep = None
                return {"ok": True}
            if state.get("awaiting_confirmation"):
                raise RuntimeError("Ожидаем подтверждения закрытия от браузера")
            state.update(running=True, until=now + 130)
        try:
            count, markers = close_zephium_siblings(token)
            self.release_closed_tabs(markers)
        except Exception:
            with self.lock:
                self.sweep = None
            raise
        with self.lock:
            if phase == "close":
                state.update(
                    running=False,
                    awaiting_confirmation=True,
                    until=time.monotonic() + 20,
                )
            else:
                self.sweep = None
        return {"closed": count}

    def release_closed_tabs(self, markers):
        if markers:
            with self.store.db() as db:
                db.executemany(
                    "DELETE FROM zephium_tabs WHERE marker=?", [(m,) for m in markers]
                )

    def confirm_closed_zephium_tabs(self):
        with self.lock, self.store.session(immediate=True) as db:
            if (
                self.store.setting("monitoring", "0") == "1"
                or db.execute("SELECT 1 FROM manual_checks").fetchone()
                or db.execute(
                    "SELECT 1 FROM check_jobs WHERE expires>?", (int(time.time()),)
                ).fetchone()
            ):
                raise ValueError(
                    "Остановите мониторинг и дождитесь завершения проверок"
                )
            db.execute("DELETE FROM zephium_tabs")

    def result(self, payload):
        with self.lock, self.store.session(immediate=True) as db:
            row = db.execute(
                "SELECT payload FROM check_jobs WHERE product_id=?",
                (payload.get("id"),),
            ).fetchone()
            job = json.loads(row[0]) if row else None
            if (
                not job
                or payload.get("id") != job["id"]
                or not hmac.compare_digest(str(payload.get("lease", "")), job["lease"])
                or time.time() > job["expires"]
            ):
                raise ValueError("Задание устарело или уже обработано")
            request = self.store.manual_request(job["id"], connection=db)
            p = self.store.product(job["id"], connection=db)
            settings = self.store.settings(
                {"interval": "600", "monitoring": "0"}, connection=db
            )
            interval = max(0, int(settings["interval"]))
            if (
                not p
                or not p["enabled"]
                or (settings["monitoring"] != "1" and not request)
            ):
                self.release(db, job["id"], request)
                return
            successful = False
            try:
                ref = parse_ref(payload.get("url", ""))
                if (ref.market, ref.article, ref.variant) != (
                    p["market"],
                    p["article"],
                    p["variant"],
                ):
                    raise PriceError(
                        "Расширение открыло другую карточку", code="identity"
                    )
                if payload.get("error"):
                    code = payload.get("code", "unavailable")
                    if code not in ("access", "rate_limit", "unavailable"):
                        code = "unavailable"
                    delay = max(0, min(365 * 86400, int(payload.get("retry_after", 0))))
                    raise PriceError(
                        str(payload["error"])[:300], code=code, retry_after=delay
                    )
                search_redirect = urlsplit(payload.get("url", "")).path == "/search/"
                if search_redirect and payload.get("kind") != "sold_out":
                    raise PriceError(
                        "Цены похожих товаров на странице поиска не принимаются"
                    )
                if payload.get("kind") == "sold_out":
                    evidence = ("product_sold_out_heading",)
                    if search_redirect:
                        evidence = ("ozon_sold_out_search",)
                    elif ref.market == "wb":
                        evidence += (
                            "wb_sold_out_purchase_panel",
                            "wb_wallet_price_missing",
                        )
                    if (
                        payload.get("availability") != "out_of_stock"
                        or payload.get("evidence") not in evidence
                        or payload.get("price") is not None
                    ):
                        raise PriceError("Отсутствие товара не подтверждено")
                    snapshot = Snapshot(ref, p["name"], None, available=False)
                elif payload.get("kind") == "json":
                    data = payload.get("data", {})
                    if ref.market == "wb":
                        raise PriceError(
                            "JSON с обычной ценой WB не подтверждает цену с WB Кошельком. Обновите расширение до 0.4.2"
                        )
                    snapshot = parse_ozon(data, ref)
                    snapshot.source = (
                        "Ozon: цена по карте, расширение обычного браузера"
                    )
                elif payload.get("kind") == "visible":
                    expected = "ozon_card" if ref.market == "ozon" else "wb_wallet"
                    if (
                        payload.get("price_kind") != expected
                        or payload.get("currency") != "RUB"
                    ):
                        raise PriceError(
                            "WB: для цены с Кошельком обновите расширение до 0.4.2"
                            if ref.market == "wb"
                            else "Тип цены не подтверждён"
                        )
                    if (
                        type(payload.get("price")) is not int
                        or not 0 < payload["price"] <= 10**10
                    ):
                        raise PriceError("Видимая цена не подтверждена")
                    snapshot = Snapshot(
                        ref,
                        str(payload.get("name", ""))[:300],
                        payload.get("price"),
                        seller=str(payload.get("seller", ""))[:50],
                        source=(
                            "WB: цена с WB Кошельком"
                            if ref.market == "wb"
                            else "Ozon: цена по карте"
                        )
                        + ", видимая цена в расширении браузера",
                    )
                    if not snapshot.name:
                        raise PriceError("Название карточки не подтверждено")
                else:
                    raise PriceError("Расширение не подтвердило источник цены")
                self.store.record(p["id"], snapshot, interval, connection=db)
                successful = snapshot.price is not None or snapshot.available is False
            except PriceError as error:
                self.store.failure(p["id"], error, interval, connection=db)
                if error.code in ("access", "rate_limit"):
                    self.store.cooldown(
                        p["market"],
                        int(time.time()) + max(60, error.retry_after),
                        error.code,
                        connection=db,
                    )
            except (ValueError, TypeError, KeyError, AttributeError):
                self.store.failure(
                    p["id"],
                    PriceError("Расширение передало неподтверждённую структуру данных"),
                    interval,
                    connection=db,
                )
            self.release(db, job["id"], request)
            self.timing(job, successful)

    @staticmethod
    def release(db, pid, request=None):
        db.execute("DELETE FROM check_jobs WHERE product_id=?", (pid,))
        if request:
            db.execute(
                "DELETE FROM manual_checks WHERE product_id=? AND request=?",
                (pid, request),
            )

    def start(self):
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(5)

            def log_message(self, *args):
                pass  # Never log request headers or pairing codes.

            def origin_allowed(self):
                origin = self.headers.get("Origin", "")
                return not origin or bool(
                    re.fullmatch(r"chrome-extension://[a-p]{32}", origin)
                )

            def reply(self, status, data):
                body = json.dumps(data, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if self.origin_allowed() and (origin := self.headers.get("Origin")):
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                self.end_headers()
                self.wfile.write(body)

            def authorized(self):
                host = self.headers.get("Host", "")
                return (
                    host == f"127.0.0.1:{bridge.port}"
                    and self.origin_allowed()
                    and hmac.compare_digest(
                        self.headers.get("Authorization", "").encode(),
                        f"Bearer {bridge.key}".encode(),
                    )
                )

            def browser(self):
                value = self.headers.get("X-PaintWatch-Browser")
                return value if value in ("chrome", "zephium", "msedge") else "legacy"

            def do_OPTIONS(self):
                if not self.origin_allowed():
                    self.reply(403, {"error": "Origin denied"})
                    return
                self.send_response(204)
                if origin := self.headers.get("Origin"):
                    self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
                self.send_header(
                    "Access-Control-Allow-Headers",
                    "Authorization,Content-Type,X-PaintWatch-Browser",
                )
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.end_headers()

            def do_GET(self):
                if (
                    self.path == "/zephium-tab"
                    or re.fullmatch(
                        r"/zephium-finish/[0-9]{10}-[0-9a-f]{32}", self.path
                    )
                    or re.fullmatch(r"/zephium-keeper/[0-9a-f]{32}", self.path)
                ) and self.headers.get("Host") == f"127.0.0.1:{bridge.port}":
                    body = b"<!doctype html><meta charset=utf-8><title>PaintWatch</title>PaintWatch"
                    if self.path.startswith("/zephium-keeper/"):
                        title = "PaintWatch " + self.path.rsplit("/", 1)[1]
                        body = f"<!doctype html><meta charset=utf-8><title>{title}</title>PaintWatch".encode()
                    if self.path.startswith("/zephium-finish/"):
                        title = "PaintWatch done " + self.path.rsplit("/", 1)[1]
                        body = f"<!doctype html><meta charset=utf-8><title>{title}</title>PaintWatch".encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header(
                        "Content-Security-Policy",
                        "default-src 'none'; frame-ancestors 'none'",
                    )
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif not self.authorized():
                    self.reply(403, {"error": "Код подключения не принят"})
                elif self.path == "/v1/status":
                    bridge.touch(self.browser())
                    self.reply(200, bridge.status(self.browser()))
                else:
                    self.reply(404, {"error": "Not found"})

            def do_POST(self):
                if not self.authorized():
                    self.reply(403, {"error": "Код подключения не принят"})
                    return
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 <= size <= 131072:
                        self.reply(413, {"error": "Payload too large"})
                        return
                    payload = json.loads(self.rfile.read(size) or b"{}")
                    if not isinstance(payload, dict):
                        raise ValueError
                    bridge.touch(self.browser())
                    if self.path == "/v1/next":
                        if payload.get("protocol") != 2:
                            self.reply(
                                409,
                                {
                                    "error": "Обновите расширение PaintWatch до версии 0.3"
                                },
                            )
                            return
                        if self.browser() == "zephium" and (
                            payload.get("desktop_tab") is not True
                            or payload.get("native_finish") is not True
                        ):
                            self.reply(
                                409,
                                {
                                    "error": "Обновите extension-Zephium до версии 0.4.19"
                                },
                            )
                            return
                        self.reply(
                            200,
                            {
                                "job": bridge.job(
                                    payload.get("client"),
                                    payload.get("slot"),
                                    self.browser(),
                                    desktop_tab=payload.get("desktop_tab") is True,
                                )
                            },
                        )
                    elif self.path == "/v1/close-tabs" and self.browser() == "zephium":
                        markers = payload.get("markers")
                        if (
                            not isinstance(markers, list)
                            or not 1 <= len(markers) <= 128
                            or any(
                                not isinstance(m, str)
                                or not re.fullmatch(r"[0-9]{10}-[0-9a-f]{32}", m)
                                for m in markers
                            )
                        ):
                            raise ValueError("Неверная метка вкладки")
                        closed = bridge.finished_tabs.close_rows(markers)
                        bridge.release_closed_tabs(closed)
                        self.reply(200, {"closed": closed})
                    elif self.path == "/v1/sweep" and self.browser() == "zephium":
                        self.reply(
                            200,
                            bridge.zephium_cleanup(
                                payload.get("client"),
                                payload.get("token"),
                                payload.get("phase"),
                            ),
                        )
                    elif self.path == "/v1/result":
                        bridge.result(payload)
                        self.reply(200, {"ok": True})
                    else:
                        self.reply(404, {"error": "Not found"})
                except RuntimeError as error:
                    self.reply(503, {"error": str(error)})
                except (ValueError, TypeError, KeyError, AttributeError):
                    self.reply(409, {"error": "Задание или данные не приняты"})

        try:
            self.server = BridgeHTTPServer(("127.0.0.1", self.port), Handler)
        except OSError:
            raise RuntimeError(
                "Не удалось открыть локальное подключение расширения: порт 18765 занят"
            ) from None
        self.port = self.server.server_address[1]
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=self.server.serve_forever, name="PaintWatch extension", daemon=True
        )
        self.thread.start()

    def close(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)
        self.finished_tabs.stop()
