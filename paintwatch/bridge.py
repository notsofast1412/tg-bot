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

from .domain import WB_WALLET_MISSING, PriceError, Snapshot, parse_ref
from .parsers import parse_ozon
from .runtime import Limits, resource_summary


class _LoopbackServer(ThreadingHTTPServer):
    # Up to 32 slots can request work together, while other tabs post results.
    request_queue_size = 64


class BrowserBridge:
    def __init__(self, store, key, port=18765):
        self.store, self.key, self.port = store, key, port
        self.server = None
        self.thread = None
        self.lock = threading.Lock()
        self.seen_lock = threading.Lock()
        self.last_seen = None
        self.started = time.time()
        self.recent = deque(maxlen=4096)
        self.last_market = None
        self.limits = Limits()
        self.verifying = {}

    def touch(self):
        with self.seen_lock:
            now = time.monotonic()
            if self.last_seen is None or now - self.last_seen >= 10:
                self.store.configure({"extension_seen": int(time.time())})
                self.last_seen = now

    def timing(self, job, successful, sold_out=False):
        now = time.time()
        created = job.get("created_at")
        duration = max(0, now - created) if type(created) in (int, float) else None
        self.recent.append((now, successful, duration, job["market"], sold_out))

    @staticmethod
    def summarize(samples, window):
        durations = sorted(s[2] for s in samples if s[2] is not None)
        successful = sum(s[1] for s in samples)
        sold_out = sum(s[4] for s in samples)
        return {
            "completed": len(samples),
            "successful": successful,
            "prices": successful - sold_out,
            "sold_out": sold_out,
            "failed": len(samples) - successful,
            "per_minute": round(successful * 60 / window, 1),
            "average_seconds": round(sum(durations) / len(durations), 2)
            if durations
            else None,
            "p95_seconds": round(durations[(95 * len(durations) - 1) // 100], 2)
            if durations
            else None,
        }

    @staticmethod
    def active_by_market(db, now):
        counts = {"wb": 0, "ozon": 0}
        counts.update(
            db.execute(
                "SELECT p.market, COUNT(*) FROM check_jobs j "
                "JOIN products p ON p.id=j.product_id WHERE j.expires>? GROUP BY p.market",
                (now,),
            )
        )
        return counts

    def status(self, *, details=True):
        now = int(time.time())
        with self.store.db() as db:
            settings = self.store.settings(
                {
                    "monitoring": "0",
                    "parallelism": "4",
                    "auto_parallelism": "0",
                    "cooldown_ozon": "0",
                    "cooldown_wb": "0",
                },
                connection=db,
            )
            with self.lock:
                capacity = self.limits.capacity(settings)
                maximum, auto = self.limits.config
                stalled = self.limits.stalled
                idle = (
                    int(time.monotonic() - self.limits.idle_since)
                    if self.limits.idle_since is not None
                    else 0
                )
                protected = [
                    m for m, until in self.verifying.items() if until > time.monotonic()
                ]
            monitoring = settings["monitoring"] == "1"
            by_market = self.active_by_market(db, now)
            active = sum(by_market.values())
            manual = db.execute("SELECT COUNT(*) FROM manual_checks").fetchone()[0]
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
            status = {
                "ok": True,
                "protocol": 2,
                "wb_price_kind": "wb_wallet",
                "availability_status": True,
                "monitoring": monitoring or manual > 0,
                "manual": manual,
                "parallelism": capacity,
                "maximum": maximum,
                "auto_parallelism": auto,
                "stalled": stalled and bool(ready) and not active,
                "idle_seconds": idle if ready and not active else 0,
                "recover_worker": True,
                "verification": protected,
                "active": active,
                "active_by_market": by_market,
                "paused_markets": [
                    m for m in by_market if int(settings[f"cooldown_{m}"]) > now
                ],
                "ready": ready if active < capacity else 0,
                "eligible": ready,
            }
            if not details:
                # Polling for open slots needs no history scan or percentile sort.
                return status
            status["due"] = db.execute(
                "SELECT COUNT(*) FROM products WHERE enabled=1 AND next_check<=? AND id NOT IN (SELECT product_id FROM check_jobs)",
                (now,),
            ).fetchone()[0]
            coverage = db.execute(
                "SELECT COUNT(CASE WHEN status<>'Товар закончился' THEN 1 END) regular,COALESCE(SUM(last_success IS NULL),0) unchecked,MIN(last_success) oldest FROM products WHERE enabled=1"
            ).fetchone()
            status["stock_by_market"] = dict(
                db.execute(
                    "SELECT market, COUNT(*) FROM products WHERE enabled=1 AND status='Товар закончился' GROUP BY market"
                )
            )
        with self.lock:
            limits = self.limits
            status["resources"] = resource_summary(
                limits.resources, int(time.monotonic() - limits.started)
            )
            status["limit_reason"] = limits.reason
            status["recovered"] = limits.reclaimed
            samples = [sample for sample in self.recent if sample[0] >= now - 300]
        window = max(1, min(300, now - int(self.started)))
        total = self.summarize(samples, window)
        successful = total["successful"]
        status["performance"] = {
            "window_seconds": window,
            **total,
            "by_market": {
                market: self.summarize([s for s in samples if s[3] == market], window)
                for market in by_market
            },
            "estimated_cycle_seconds": round(coverage["regular"] * window / successful)
            if successful
            else None,
            "unchecked": coverage["unchecked"],
            "oldest_success_age": max(0, now - coverage["oldest"])
            if coverage["oldest"] is not None
            else None,
        }
        return status

    def _expire_jobs(self, db, now, interval, monitoring):
        expired = db.execute(
            "SELECT j.product_id,j.payload,p.enabled,p.failures FROM check_jobs j "
            "JOIN products p ON p.id=j.product_id WHERE j.expires<=?",
            (now,),
        ).fetchall()
        for old in expired:
            pid = old["product_id"]
            request = self.store.manual_request(pid, connection=db)
            if old["enabled"] and (request or monitoring):
                # A disconnected browser can lose an entire batch. Retry once soon,
                # then use the regular backoff. Never bypass a marketplace pause.
                self.store.failure(
                    pid,
                    PriceError("Расширение не завершило проверку карточки"),
                    10 if monitoring and not old["failures"] else interval,
                    now=now,
                    connection=db,
                )
                self.timing(json.loads(old["payload"]), False)
            self.release(db, pid, request)
        self.limits.reclaimed += len(expired)
        return len(expired)

    def recover_expired(self):
        """Release abandoned leases even when Chrome no longer polls /next."""
        with self.lock, self.store.session(immediate=True) as db:
            settings = self.store.settings(
                {"interval": "600", "monitoring": "0"}, connection=db
            )
            return self._expire_jobs(
                db,
                int(time.time()),
                max(0, int(settings["interval"])),
                settings["monitoring"] == "1",
            )

    def set_verification(self, market, opened):
        with self.lock:
            if opened:
                self.verifying[market] = time.monotonic() + 15 * 60
            else:
                self.verifying.pop(market, None)

    def idle_seconds(self):
        with self.lock:
            if self.limits.idle_since is None:
                return 0
            return int(time.monotonic() - self.limits.idle_since)

    def observe(self, resources):
        status = self.status(details=False)
        with self.lock:
            cutoff = time.time() - 15
            previous = self.limits.stalled
            self.limits.update(
                resources,
                now=time.monotonic(),
                eligible=status["eligible"],
                active=status["active"],
                recent=[r for r in self.recent if r[0] >= cutoff],
            )
            return self.limits.stalled and not previous

    def reclaim_worker(self, client, previous):
        """Only the previous incarnation of this same extension lost its tabs."""
        if not all(
            isinstance(k, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", k)
            for k in (client, previous)
        ):
            raise ValueError("Неверный идентификатор расширения")
        with self.lock, self.store.session(immediate=True) as db:
            lost = db.execute(
                "SELECT product_id,payload FROM check_jobs WHERE client=?", (client,)
            ).fetchall()
            count = 0
            for row in lost:
                if json.loads(row["payload"]).get("worker") == previous:
                    # A manual request stays queued. The next job gets a fresh lease.
                    self.release(db, row["product_id"])
                    count += 1
            self.limits.reclaimed += count
            return count

    def job(self, client="local", slot=0, worker=None):
        if not isinstance(client, str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,80}", client
        ):
            raise ValueError("Неверный клиент")
        if worker is not None and (
            not isinstance(worker, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", worker)
        ):
            raise ValueError("Неверный идентификатор расширения")
        if type(slot) is not int or not 0 <= slot < 32:
            raise ValueError("Неверный слот")
        with self.lock, self.store.session(immediate=True) as db:
            now = int(time.time())
            settings = self.store.settings(
                {
                    "interval": "600",
                    "monitoring": "0",
                    "parallelism": "4",
                    "auto_parallelism": "0",
                    "check_timeout": "20",
                    "cooldown_ozon": "0",
                    "cooldown_wb": "0",
                    "wb_dest": "-1257786",
                },
                connection=db,
            )
            interval = max(0, int(settings["interval"]))
            timeout = max(1, min(120, int(settings["check_timeout"])))
            monitoring = settings["monitoring"] == "1"
            self._expire_jobs(db, now, interval, monitoring)
            capacity = self.limits.capacity(settings)
            cooldowns = {m: int(settings[f"cooldown_{m}"]) for m in ("wb", "ozon")}
            by_market = self.active_by_market(db, now)
            if (
                slot >= capacity
                or sum(by_market.values()) >= capacity
                or db.execute(
                    "SELECT 1 FROM check_jobs WHERE client=? AND slot=?",
                    (client, slot),
                ).fetchone()
            ):
                return None
            # An empty or paused market reserves no slots. Alternate equal loads,
            # including the single-slot case after the previous check finishes.
            preferred = min(
                by_market, key=lambda m: (by_market[m], m == self.last_market)
            )
            p = db.execute(
                "SELECT * FROM products WHERE enabled=1 AND ((? AND next_check<=?) OR id IN (SELECT product_id FROM manual_checks)) "
                "AND id NOT IN (SELECT product_id FROM check_jobs) "
                "AND ((market='ozon' AND ?<=?) OR (market='wb' AND ?<=?)) "
                "ORDER BY (id IN (SELECT product_id FROM manual_checks WHERE request LIKE 'single:%')) DESC, (market=?) DESC, (id IN (SELECT product_id FROM manual_checks)) DESC,next_check,COALESCE((SELECT MAX(id) FROM checks WHERE product_id=products.id),0),id LIMIT 1",
                (
                    int(monitoring),
                    now,
                    cooldowns["ozon"],
                    now,
                    cooldowns["wb"],
                    now,
                    preferred,
                ),
            ).fetchone()
            if not p:
                return None
            job = {
                k: p[k] for k in ("id", "market", "article", "variant", "url", "seller")
            }
            if worker is not None:
                job["worker"] = worker
            job.update(
                lease=secrets.token_urlsafe(24),
                expires=now + timeout + 15,
                timeout_ms=timeout * 1000,
                created_at=time.time(),
                price_kind="wb_wallet" if p["market"] == "wb" else "ozon_card",
                wb_dest=settings["wb_dest"],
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
            self.limits.progress()
            self.last_market = p["market"]
            return job

    def result(self, payload):
        with self.lock, self.store.session(immediate=True) as db:
            row = db.execute(
                "SELECT payload FROM check_jobs WHERE product_id=?",
                (payload.get("id"),),
            ).fetchone()
            job = json.loads(row[0]) if row else None
            if (
                not job
                and self.store.settings({"monitoring": "0"}, connection=db)[
                    "monitoring"
                ]
                != "1"
            ):
                # A stopped scan may still receive replies from closing tabs.
                return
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
            successful = sold_out = False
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
                if (
                    ref.market == "wb"
                    and payload.get("kind") in ("unconfirmed", "sold_out")
                    and payload.get("evidence") == "wb_wallet_price_missing"
                    and payload.get("price") is None
                ):
                    # 0.4.27 sent this as sold_out too. Missing price alone does
                    # not establish stock, even with the previous extension.
                    snapshot = Snapshot(ref, p["name"], None, issue=WB_WALLET_MISSING)
                elif payload.get("kind") == "sold_out":
                    evidence = ("product_sold_out_heading",)
                    if search_redirect:
                        evidence = ("ozon_sold_out_search",)
                    elif ref.market == "wb":
                        evidence += ("wb_sold_out_purchase_panel",)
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
                sold_out = snapshot.available is False
                successful = snapshot.price is not None or sold_out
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
            self.timing(job, successful, sold_out)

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
                    and self.headers.get("X-PaintWatch-Browser") == "chrome"
                    and self.origin_allowed()
                    and hmac.compare_digest(
                        self.headers.get("Authorization", "").encode(),
                        f"Bearer {bridge.key}".encode(),
                    )
                )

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
                if not self.authorized():
                    self.reply(
                        403,
                        {"error": "Требуется подключённое расширение Google Chrome"},
                    )
                elif self.path == "/v1/status":
                    bridge.touch()
                    self.reply(200, bridge.status(details=False))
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
                    bridge.touch()
                    if self.path == "/v1/next":
                        if payload.get("protocol") != 2:
                            self.reply(
                                409,
                                {
                                    "error": "Обновите расширение PaintWatch до версии 0.3"
                                },
                            )
                            return
                        self.reply(
                            200,
                            {
                                "job": bridge.job(
                                    payload.get("client"),
                                    payload.get("slot"),
                                    payload.get("worker"),
                                )
                            },
                        )
                    elif self.path == "/v1/recover":
                        count = bridge.reclaim_worker(
                            payload.get("client"), payload.get("previous")
                        )
                        self.reply(200, {"ok": True, "recovered": count})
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
            self.server = _LoopbackServer(("127.0.0.1", self.port), Handler)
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
