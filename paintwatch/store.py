from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import sqlite3
import re
import secrets
import time

from .domain import CURRENT_PRICE_STATUSES, TAGS, WB_WALLET_MISSING, PriceError

CARD_ALERT_THRESHOLDS = {"wb": (200, 50), "ozon": (200, 150)}
CARD_ALERT_STEP = 100
SOLD_OUT_INTERVAL = 12 * 60 * 60
REPEAT_DROP = 1500  # kopecks; cumulative decrease from the last confirmed notification


class Store:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "prices.sqlite3"
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, 3, 4):
                raise RuntimeError("Эта база создана другой версией программы")
            previous_policy = (
                db.execute(
                    "SELECT value FROM settings WHERE key='wb_price_kind'"
                ).fetchone()
                if version == 4
                else None
            )
            policy_change = version == 4 and (
                not previous_policy or previous_policy[0] != "wb_wallet"
            )
            if version in (1, 2, 3) or policy_change:
                self.backup()
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tags(name TEXT PRIMARY KEY,threshold INTEGER NOT NULL CHECK(threshold>0));
                CREATE TABLE IF NOT EXISTS products(
                    id INTEGER PRIMARY KEY,market TEXT NOT NULL,article TEXT NOT NULL,variant TEXT NOT NULL,
                    url TEXT NOT NULL,name TEXT NOT NULL,batch TEXT NOT NULL DEFAULT '',
                    tag TEXT NOT NULL REFERENCES tags(name),custom_threshold INTEGER,
                    enabled INTEGER NOT NULL DEFAULT 1,price INTEGER,last_success INTEGER,
                    last_attempt INTEGER,next_check INTEGER NOT NULL DEFAULT 0,
                    below INTEGER,generation INTEGER NOT NULL DEFAULT 0,failures INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'Ожидает проверки',issue TEXT NOT NULL DEFAULT '',
                    seller TEXT NOT NULL DEFAULT '',color TEXT NOT NULL DEFAULT '',
                    volume TEXT NOT NULL DEFAULT '',pack TEXT NOT NULL DEFAULT '',alert_price INTEGER,
                    UNIQUE(market,article,variant)
                );
                CREATE TABLE IF NOT EXISTS history(
                    id INTEGER PRIMARY KEY,product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                    price INTEGER NOT NULL,observed_at INTEGER NOT NULL,source TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS checks(
                    id INTEGER PRIMARY KEY,product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                    checked_at INTEGER NOT NULL,ok INTEGER NOT NULL,reason TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS outbox(
                    id INTEGER PRIMARY KEY,product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                    generation INTEGER NOT NULL,price INTEGER NOT NULL,threshold INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending',created_at INTEGER NOT NULL,
                    next_try INTEGER NOT NULL DEFAULT 0,attempts INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',previous_price INTEGER,UNIQUE(product_id,generation)
                );
                CREATE INDEX IF NOT EXISTS checks_product ON checks(product_id,checked_at);
                CREATE INDEX IF NOT EXISTS history_product ON history(product_id,observed_at);
                CREATE INDEX IF NOT EXISTS products_with_issues ON products(id) WHERE enabled=1 AND issue<>'';
                CREATE INDEX IF NOT EXISTS market_issues ON products(market,id) WHERE enabled=1 AND issue<>'';
                CREATE INDEX IF NOT EXISTS products_due ON products(enabled,next_check);
                CREATE INDEX IF NOT EXISTS checks_latest ON checks(product_id,id);
                CREATE INDEX IF NOT EXISTS outbox_state ON outbox(state,id);
                CREATE TABLE IF NOT EXISTS check_jobs(
                    product_id INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
                    lease TEXT NOT NULL UNIQUE,expires INTEGER NOT NULL,
                    client TEXT NOT NULL,slot INTEGER NOT NULL,payload TEXT NOT NULL,
                    UNIQUE(client,slot)
                );
                CREATE TABLE IF NOT EXISTS manual_checks(
                    product_id INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
                    request TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS telegram_deals_members(
                    bot TEXT NOT NULL,chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
                    PRIMARY KEY(bot,chat_id,user_id)
                );
                CREATE TABLE IF NOT EXISTS telegram_members(
                    bot TEXT NOT NULL,chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
                    username TEXT NOT NULL,active INTEGER NOT NULL,
                    PRIMARY KEY(bot,chat_id,user_id)
                );
                CREATE TABLE IF NOT EXISTS telegram_mention_jobs(
                    bot TEXT NOT NULL,chat_id INTEGER NOT NULL,requester INTEGER NOT NULL,
                    state TEXT NOT NULL,next_try REAL NOT NULL DEFAULT 0,
                    sent INTEGER NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(bot,chat_id)
                );
                CREATE TABLE IF NOT EXISTS telegram_mention_targets(
                    bot TEXT NOT NULL,chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending',
                    PRIMARY KEY(bot,chat_id,user_id),
                    FOREIGN KEY(bot,chat_id) REFERENCES telegram_mention_jobs(bot,chat_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS telegram_mention_pending ON telegram_mention_targets(bot,chat_id,state,user_id);
            """)
            db.execute("BEGIN IMMEDIATE")
            # Release unfinished native-tab jobs once when upgrading the old database.
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='zephium_tabs'"
            ).fetchone():
                native_jobs = "SELECT product_id FROM check_jobs WHERE json_extract(payload,'$.staging_url') IS NOT NULL"
                db.execute(
                    f"UPDATE products SET status='Ожидает проверки',next_check=0 WHERE status='Проверяется' AND id IN ({native_jobs})"
                )
                db.execute(
                    f"DELETE FROM check_jobs WHERE product_id IN ({native_jobs})"
                )
                db.execute("DROP TABLE zephium_tabs")
                db.execute(
                    "DELETE FROM settings WHERE key IN ('monitor_browser','browser','extension_seen') OR key GLOB 'extension_seen_*'"
                )
            if "name_edited" not in {
                r["name"] for r in db.execute("PRAGMA table_info(products)")
            }:
                db.execute(
                    "ALTER TABLE products ADD COLUMN name_edited INTEGER NOT NULL DEFAULT 0"
                )
            # A historical combined alert cannot be assigned to either marketplace.
            columns = {
                r["name"] for r in db.execute("PRAGMA table_info(card_error_alerts)")
            }
            if columns and "market" not in columns:
                db.execute("DROP TRIGGER IF EXISTS card_alert_reset_update")
                db.execute("DROP TRIGGER IF EXISTS card_alert_reset_delete")
                db.execute("DROP TABLE card_error_alerts")
            db.execute("""CREATE TABLE IF NOT EXISTS card_error_alerts(
                owner INTEGER NOT NULL, market TEXT NOT NULL, level INTEGER NOT NULL,
                claim TEXT, retry_at INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(owner,market))""")
            # Existing databases have the old WB reset boundary embedded in trigger SQL.
            wb_reset = CARD_ALERT_THRESHOLDS["wb"][1]
            if db.execute(
                "INSERT INTO settings(key,value) VALUES('wb_alert_reset_threshold',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE value<>excluded.value",
                (str(wb_reset),),
            ).rowcount:
                db.execute("DROP TRIGGER IF EXISTS card_alert_wb_reset_update")
                db.execute("DROP TRIGGER IF EXISTS card_alert_wb_reset_delete")
                db.execute(
                    "UPDATE card_error_alerts SET level=0,claim=NULL,retry_at=0 WHERE market='wb' "
                    "AND NOT EXISTS (SELECT 1 FROM products WHERE market='wb' AND enabled=1 AND issue<>'' LIMIT 1 OFFSET ?)",
                    (wb_reset,),
                )
            # Observe recovery even if the count rises again before the next Telegram poll.
            for market, (_, reset) in CARD_ALERT_THRESHOLDS.items():
                for event, condition in (
                    ("DELETE", ""),
                    ("UPDATE OF issue,enabled", "AND (NEW.enabled<>1 OR NEW.issue='')"),
                ):
                    name = f"card_alert_{market}_reset_{event.split()[0].lower()}"
                    db.execute(f"""
                        CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON products
                        WHEN OLD.market='{market}' AND OLD.enabled=1 AND OLD.issue<>'' {condition}
                             AND EXISTS (SELECT 1 FROM card_error_alerts WHERE market='{market}' AND (level>0 OR retry_at>0))
                        BEGIN
                            UPDATE card_error_alerts SET level=0,claim=NULL,retry_at=0
                            WHERE market='{market}' AND NOT EXISTS (
                                SELECT 1 FROM products WHERE market='{market}' AND enabled=1 AND issue<>''
                                LIMIT 1 OFFSET {reset}
                            );
                        END
                    """)
            if version in (1, 2, 3):
                for table, column in (
                    ("products", "alert_price"),
                    ("outbox", "previous_price"),
                ):
                    if column not in {
                        r["name"] for r in db.execute(f"PRAGMA table_info({table})")
                    }:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} INTEGER")
                # Earlier versions did not persist the actual price used by sendMessage.
                # Start quietly at the last known price instead of guessing that price.
                db.execute("UPDATE products SET alert_price=price WHERE below=1")
            if db.execute(
                "INSERT OR IGNORE INTO settings(key,value) VALUES('sold_out_12h_migrated','1')"
            ).rowcount:
                db.execute(
                    "UPDATE products SET next_check=last_success+? "
                    "WHERE status='Товар закончился' AND last_success IS NOT NULL",
                    (SOLD_OUT_INTERVAL,),
                )
            # Old builds persisted a temporary label. New checks only overlay it
            # for the lifetime of their lease, leaving the last result intact.
            db.execute(
                "UPDATE products SET status=CASE WHEN issue<>'' THEN 'Ошибка' "
                "WHEN last_success IS NOT NULL AND price IS NOT NULL THEN 'Проверено' "
                "ELSE 'Ожидает проверки' END "
                "WHERE status IN ('Проверяется','Проверяется в Chrome')"
            )
            db.execute("PRAGMA user_version=4")
            db.executemany("INSERT OR IGNORE INTO tags VALUES(?,?)", TAGS)
            policy = db.execute(
                "SELECT value FROM settings WHERE key='wb_price_kind'"
            ).fetchone()
            if not policy or policy[0] != "wb_wallet":
                # A different payment type starts a new price series; keep the audit history.
                db.execute(
                    "UPDATE outbox SET state='cancelled',error='WB: выбран мониторинг цены с Кошельком' WHERE product_id IN (SELECT id FROM products WHERE market='wb') AND state IN ('pending','blocked')"
                )
                db.execute(
                    "UPDATE products SET price=NULL,last_success=NULL,below=NULL,alert_price=NULL,next_check=0,failures=0,generation=generation+1,status='Ожидает цены с WB Кошельком',issue='' WHERE market='wb'"
                )
                db.execute(
                    "DELETE FROM check_jobs WHERE product_id IN (SELECT id FROM products WHERE market='wb')"
                )
                db.execute(
                    "INSERT INTO settings VALUES('wb_price_kind','wb_wallet') ON CONFLICT(key) DO UPDATE SET value='wb_wallet'"
                )

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @contextmanager
    def session(self, connection=None, *, immediate=False):
        """Join the caller's transaction, or open a connection for a standalone call."""
        if connection is not None:
            yield connection
            return
        with self.db() as db:
            if immediate:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def setting(self, key, default=""):
        with self.db() as db:
            row = db.execute(
                "SELECT value FROM settings WHERE key=?", (key,)
            ).fetchone()
            return row[0] if row else default

    def settings(self, defaults, *, connection=None):
        values = {key: str(value) for key, value in defaults.items()}
        if not values:
            return values
        placeholders = ",".join("?" for _ in values)
        with self.session(connection) as db:
            values.update(
                db.execute(
                    f"SELECT key,value FROM settings WHERE key IN ({placeholders})",
                    tuple(values),
                ).fetchall()
            )
        return values

    def configure(self, values):
        with self.db() as db:
            db.executemany(
                "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE settings.value<>excluded.value",
                [(k, str(v)) for k, v in values.items()],
            )

    def tags(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM tags ORDER BY rowid")]

    def add_tag(self, name, threshold):
        name = "#" + name.strip().lstrip("#").casefold()
        if not re.fullmatch(r"#[\w-]{1,50}", name):
            raise ValueError(
                "Тег: до 50 букв, цифр, дефисов или подчёркиваний, без пробелов"
            )
        if type(threshold) is not int or not 0 < threshold <= 10**10:
            raise ValueError("Укажите положительный порог цены")
        try:
            with self.db() as db:
                db.execute("INSERT INTO tags VALUES(?,?)", (name, threshold))
        except sqlite3.IntegrityError:
            raise ValueError("Такой тег уже существует") from None
        return name

    def request_scan(self):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT OR IGNORE INTO manual_checks SELECT id,? FROM products WHERE enabled=1",
                (secrets.token_urlsafe(16),),
            )
            return db.execute("SELECT COUNT(*) FROM manual_checks").fetchone()[0]

    def request_single_check(self, pid):
        with self.session(immediate=True) as db:
            if not db.execute(
                "SELECT 1 FROM products WHERE id=? AND enabled=1", (pid,)
            ).fetchone():
                return False
            db.execute(
                "INSERT INTO manual_checks(product_id, request) VALUES(?,?) "
                "ON CONFLICT(product_id) DO UPDATE SET request=excluded.request "
                "WHERE manual_checks.request NOT LIKE 'single:%'",
                (pid, "single:" + secrets.token_urlsafe(16)),
            )
            return True

    def monitor_last_seen(self):
        return int(self.setting("extension_seen", "0"))

    def manual_request(self, pid, *, connection=None):
        with self.session(connection) as db:
            row = db.execute(
                "SELECT request FROM manual_checks WHERE product_id=?", (pid,)
            ).fetchone()
            return row[0] if row else None

    def stop_monitoring(self):
        with self.db() as db:
            db.execute(
                "INSERT INTO settings VALUES('monitoring','0') ON CONFLICT(key) DO UPDATE SET value='0'"
            )
            db.execute("DELETE FROM manual_checks")

            db.execute("DELETE FROM check_jobs")

    _product_query = (
        "SELECT p.*, COALESCE(p.custom_threshold,t.threshold) threshold, j.product_id checking "
        "FROM products p JOIN tags t ON t.name=p.tag "
        "LEFT JOIN check_jobs j ON j.product_id=p.id AND j.expires>? "
    )

    @staticmethod
    def _product_row(row):
        product = dict(row)
        if product.pop("checking") is not None and product["enabled"]:
            product["status"] = "Проверяется"
        return product

    def products(self):
        with self.db() as db:
            return [
                self._product_row(row)
                for row in db.execute(
                    self._product_query + "ORDER BY p.id DESC", (int(time.time()),)
                )
            ]

    def needs_chrome(self, *, require_autostart=True):
        with self.db() as db:
            settings = self.settings(
                {"collector": "extension", "auto_open_chrome": "1", "monitoring": "0"},
                connection=db,
            )
            if settings["collector"] != "extension" or (
                require_autostart and settings["auto_open_chrome"] != "1"
            ):
                return False
            return bool(
                db.execute(
                    "SELECT EXISTS(SELECT 1 FROM manual_checks) OR "
                    "(? AND EXISTS(SELECT 1 FROM products WHERE enabled=1))",
                    (settings["monitoring"] == "1",),
                ).fetchone()[0]
            )

    def has_enabled_products(self):
        with self.db() as db:
            return (
                db.execute("SELECT 1 FROM products WHERE enabled=1 LIMIT 1").fetchone()
                is not None
            )

    def card_issues(self, *, connection=None, limit=-1, market=None):
        market_filter = " AND market=?" if market else ""
        with self.session(connection) as db:
            return [
                f"{row['market'].upper()} #{row['id']} {row['name'][:60]}: {row['issue'][:200]}"
                for row in db.execute(
                    f"SELECT id,market,name,issue FROM products WHERE enabled=1 AND issue<>''{market_filter} ORDER BY id LIMIT ?",
                    (market, limit) if market else (limit,),
                )
            ]

    def claim_card_alert(self, owner, market, now):
        start, _ = CARD_ALERT_THRESHOLDS[market]
        with self.session(immediate=True) as db:
            count = db.execute(
                "SELECT COUNT(*) FROM products WHERE market=? AND enabled=1 AND issue<>''",
                (market,),
            ).fetchone()[0]
            if count < start:
                return None
            row = db.execute(
                "SELECT level,retry_at FROM card_error_alerts WHERE owner=? AND market=?",
                (owner, market),
            ).fetchone()
            previous = row["level"] if row else 0
            level = start + (count - start) // CARD_ALERT_STEP * CARD_ALERT_STEP
            if level <= previous or (row and row["retry_at"] > now):
                return None
            # Persist before sending so a restart or a lost reply cannot duplicate this level.
            claim = secrets.token_urlsafe(16)
            db.execute(
                "INSERT INTO card_error_alerts(owner,market,level,claim) VALUES(?,?,?,?) "
                "ON CONFLICT(owner,market) DO UPDATE SET level=excluded.level,claim=excluded.claim,retry_at=0",
                (owner, market, level, claim),
            )
            return (
                count,
                self.card_issues(connection=db, limit=6, market=market),
                claim,
                previous,
            )

    def retry_card_alert(self, owner, market, claim, previous, retry_at):
        with self.db() as db:
            db.execute(
                "UPDATE card_error_alerts SET level=?,retry_at=?,claim=NULL WHERE owner=? AND market=? AND claim=?",
                (previous, retry_at, owner, market, claim),
            )

    def product(self, pid, *, connection=None):
        with self.session(connection) as db:
            row = db.execute(
                self._product_query + "WHERE p.id=?", (int(time.time()), pid)
            ).fetchone()
            return self._product_row(row) if row else None

    def interval(self):
        return max(0, int(self.setting("interval", "600")))

    def parallelism(self):
        return max(1, min(32, int(self.setting("parallelism", "4"))))

    def check_timeout(self):
        return max(1, min(120, int(self.setting("check_timeout", "20"))))

    def add(self, refs, name, tag, threshold=None, *, clear_setting=None):
        added = 0
        with self.db() as db:
            for ref in refs:
                cursor = db.execute(
                    "INSERT OR IGNORE INTO products(market,article,variant,url,name,batch,tag,custom_threshold) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        ref.market,
                        ref.article,
                        ref.variant,
                        ref.url,
                        name or ref.article,
                        name,
                        tag,
                        threshold,
                    ),
                )
                added += cursor.rowcount
            if clear_setting is not None:
                db.execute("UPDATE settings SET value='' WHERE key=?", (clear_setting,))
        return added

    def _rebase(self, db, pid):
        db.execute(
            "UPDATE products SET below=CASE WHEN price IS NULL THEN NULL ELSE price < COALESCE(custom_threshold,(SELECT threshold FROM tags WHERE name=products.tag)) END,alert_price=CASE WHEN price < COALESCE(custom_threshold,(SELECT threshold FROM tags WHERE name=products.tag)) THEN price ELSE NULL END,generation=generation+1 WHERE id=?",
            (pid,),
        )
        db.execute(
            "UPDATE outbox SET state='cancelled',error='Условия мониторинга изменены' WHERE product_id=? AND state IN ('pending','blocked')",
            (pid,),
        )

    def edit(self, pid, name, tag, threshold, color, volume, pack):
        with self.db() as db:
            old = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
            if not old:
                return
            db.execute(
                "UPDATE products SET name_edited=CASE WHEN name<>? THEN 1 ELSE name_edited END,name=?,tag=?,custom_threshold=?,color=?,volume=?,pack=? WHERE id=?",
                (name, name, tag, threshold, color, volume, pack, pid),
            )
            if old["tag"] != tag or old["custom_threshold"] != threshold:
                self._rebase(db, pid)

    def edit_tag(self, name, threshold):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT threshold FROM tags WHERE name=?", (name,)
            ).fetchone()
            if not old or old["threshold"] == threshold:
                return
            db.execute("UPDATE tags SET threshold=? WHERE name=?", (threshold, name))
            for row in db.execute(
                "SELECT id FROM products WHERE tag=? AND custom_threshold IS NULL",
                (name,),
            ).fetchall():
                self._rebase(db, row["id"])

    def enable(self, pid, enabled):
        with self.db() as db:
            db.execute("UPDATE products SET enabled=? WHERE id=?", (int(enabled), pid))
            if not enabled:
                db.execute("DELETE FROM check_jobs WHERE product_id=?", (pid,))
                db.execute("DELETE FROM manual_checks WHERE product_id=?", (pid,))
                db.execute(
                    "UPDATE outbox SET state='cancelled',error='Товар на паузе' WHERE product_id=? AND state IN ('pending','blocked')",
                    (pid,),
                )

    def delete(self, pid):
        with self.db() as db:
            db.execute("DELETE FROM products WHERE id=?", (pid,))

    def request_check(self, pid=None):
        # Reschedule without bypassing active leases or marketplace cooldowns.
        interval = self.interval()
        with self.db() as db:
            if pid:
                db.execute(
                    "UPDATE products SET next_check=COALESCE(last_attempt,0)+? WHERE id=? AND status<>'Товар закончился' AND issue<>?",
                    (interval, pid, WB_WALLET_MISSING),
                )
            else:
                db.execute(
                    "UPDATE products SET next_check=COALESCE(last_attempt,0)+? WHERE enabled=1 AND status<>'Товар закончился' AND issue<>?",
                    (interval, WB_WALLET_MISSING),
                )

    def cooldown(self, market, until, reason, *, connection=None):
        with self.session(connection, immediate=True) as db:
            current = dict(
                db.execute(
                    "SELECT key,value FROM settings WHERE key IN (?,?)",
                    (f"cooldown_{market}", f"cooldown_reason_{market}"),
                ).fetchall()
            )
            previous = int(current.get(f"cooldown_{market}", "0"))
            if until > 0 and previous > time.time():
                # Parallel failures must never shorten an existing marketplace pause.
                until = max(until, previous)
                if current.get(f"cooldown_reason_{market}") == "rate_limit":
                    reason = "rate_limit"
            db.executemany(
                "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [
                    (f"cooldown_{market}", str(until)),
                    (f"cooldown_reason_{market}", reason),
                ],
            )

    @staticmethod
    def _clear_verification_pause(db, market):
        if market not in ("wb", "ozon"):
            raise ValueError("Неизвестная площадка")
        current = dict(
            db.execute(
                "SELECT key,value FROM settings WHERE key IN (?,?)",
                (f"cooldown_{market}", f"cooldown_reason_{market}"),
            ).fetchall()
        )
        if (
            current.get(f"cooldown_reason_{market}") == "rate_limit"
            and int(current.get(f"cooldown_{market}", "0")) > time.time()
        ):
            raise ValueError("Пауза HTTP 429 ещё действует. Дождитесь окончания")
        db.executemany(
            "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [(f"cooldown_{market}", "0"), (f"cooldown_reason_{market}", "")],
        )

    def resume_market_after_verification(self, market):
        with self.session(immediate=True) as db:
            self._clear_verification_pause(db, market)
            return db.execute(
                "UPDATE products SET next_check=0 WHERE market=? AND enabled=1 "
                "AND status='Нужна ручная проверка'",
                (market,),
            ).rowcount

    def resume_after_verification(self, pid):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT market FROM products WHERE id=?", (pid,)
            ).fetchone()
            if not row:
                return
            market = row["market"]
            self._clear_verification_pause(db, market)
            db.execute("UPDATE products SET next_check=0 WHERE id=?", (pid,))

    def record(self, pid, snapshot, interval, now=None, *, connection=None):
        now = int(time.time()) if now is None else now
        with self.session(connection, immediate=True) as db:
            row = db.execute(
                "SELECT p.*,COALESCE(p.custom_threshold,t.threshold) threshold FROM products p JOIN tags t ON t.name=p.tag WHERE id=?",
                (pid,),
            ).fetchone()
            if not row or not row["enabled"]:
                return
            p = dict(row)
            if (
                snapshot.ref.market != p["market"]
                or snapshot.ref.article != p["article"]
                or snapshot.ref.variant != p["variant"]
            ):
                raise PriceError("Получены данные другой карточки", code="identity")
            if snapshot.available is False:
                if snapshot.price is not None:
                    raise PriceError(
                        "У закончившегося товара не может быть текущей цены"
                    )
                db.execute(
                    "UPDATE outbox SET state='cancelled',error='Товар закончился' WHERE product_id=? AND state IN ('pending','blocked')",
                    (pid,),
                )
                db.execute(
                    "UPDATE products SET price=NULL,last_success=?,last_attempt=?,next_check=?,failures=0,status='Товар закончился',issue='',generation=generation+1,below=CASE WHEN alert_price IS NULL THEN NULL ELSE below END WHERE id=?",
                    (now, now, now + SOLD_OUT_INTERVAL, pid),
                )
                db.execute(
                    "INSERT INTO checks(product_id,checked_at,ok,reason) VALUES(?,?,1,'Товар закончился')",
                    (pid, now),
                )
                return
            wallet_missing = (
                p["market"] == "wb"
                and snapshot.price is None
                and snapshot.issue == WB_WALLET_MISSING
            )
            if not wallet_missing and p["seller"] and snapshot.seller != p["seller"]:
                raise PriceError(
                    "Продавец изменился или не подтверждён; проверьте карточку",
                    code="seller_changed",
                )
            if snapshot.price is not None and (
                type(snapshot.price) is not int or not 0 < snapshot.price <= 10**10
            ):
                raise PriceError("Некорректная цена", code="invalid_price")
            db.execute(
                "INSERT INTO checks(product_id,checked_at,ok,reason) VALUES(?,?,?,?)",
                (pid, now, int(snapshot.price is not None), snapshot.issue),
            )
            if snapshot.price is None:
                delay = max(5, interval)
                if wallet_missing:
                    delay = 900 if p["issue"] == WB_WALLET_MISSING else 300
                db.execute(
                    "UPDATE products SET status='Цена неизвестна',issue=?,last_attempt=?,next_check=?,failures=failures+1 WHERE id=?",
                    (snapshot.issue, now, now + delay, pid),
                )
                return
            below = snapshot.price < p["threshold"]
            if snapshot.price != p["price"]:
                db.execute(
                    "INSERT INTO history(product_id,price,observed_at,source) VALUES(?,?,?,?)",
                    (pid, snapshot.price, now, snapshot.source),
                )
            if not below:
                db.execute(
                    "UPDATE outbox SET state='cancelled',error='Цена больше не ниже порога' WHERE product_id=? AND state IN ('pending','blocked')",
                    (pid,),
                )
            name = p["name"]
            if p["market"] == "wb":
                # Old extensions sometimes saved the review score as a product heading.
                legacy_score = (
                    not p["batch"]
                    and not p["name_edited"]
                    and re.fullmatch(r"[0-5][.,][0-9]", name)
                )
                if (
                    (name == p["article"] or legacy_score)
                    and snapshot.name
                    and snapshot.name != p["article"]
                    and not re.fullmatch(r"[0-5][.,][0-9]", snapshot.name)
                ):
                    name = snapshot.name
            elif name == p["article"]:
                name = snapshot.name
            db.execute(
                "UPDATE products SET name=?,price=?,below=?,alert_price=CASE WHEN ? THEN alert_price ELSE NULL END,last_success=?,last_attempt=?,next_check=?,failures=0,status='Проверено',issue='',seller=?,color=CASE WHEN color='' THEN ? ELSE color END,volume=CASE WHEN volume='' THEN ? ELSE volume END,pack=CASE WHEN pack='' THEN ? ELSE pack END WHERE id=?",
                (
                    name,
                    snapshot.price,
                    int(below),
                    int(below),
                    now,
                    now,
                    now + interval,
                    snapshot.seller,
                    snapshot.color,
                    snapshot.volume,
                    snapshot.pack,
                    pid,
                ),
            )

            self._plan_alert(db, pid, now, initial=below and p["below"] != 1)

    def _plan_alert(self, db, pid, now, initial=False):
        p = db.execute(
            "SELECT p.*,COALESCE(p.custom_threshold,t.threshold) threshold FROM products p JOIN tags t ON t.name=p.tag WHERE p.id=?",
            (pid,),
        ).fetchone()
        if (
            not p
            or not p["enabled"]
            or not p["below"]
            or p["price"] is None
            or p["failures"]
            or p["status"] not in CURRENT_PRICE_STATUSES
            or p["last_success"] is None
            or now - p["last_success"] > 900
        ):
            return
        previous = None if initial else p["alert_price"]
        if not initial:
            active = db.execute(
                "SELECT * FROM outbox WHERE product_id=? AND generation=? AND state IN ('pending','blocked','sending','uncertain')",
                (pid, p["generation"]),
            ).fetchone()
            if active:
                if (
                    active["previous_price"] is not None
                    and active["previous_price"] - p["price"] < REPEAT_DROP
                    and active["state"] in ("pending", "blocked")
                ):
                    db.execute(
                        "UPDATE outbox SET state='cancelled',error='Снижение меньше 15 ₽' WHERE id=?",
                        (active["id"],),
                    )
                return
            if previous is None or previous - p["price"] < REPEAT_DROP:
                return
        generation = p["generation"] + 1
        db.execute(
            "INSERT INTO outbox(product_id,generation,price,threshold,created_at,previous_price) VALUES(?,?,?,?,?,?)",
            (pid, generation, p["price"], p["threshold"], now, previous),
        )
        db.execute("UPDATE products SET generation=? WHERE id=?", (generation, pid))

    def failure(self, pid, error, interval, now=None, *, connection=None):
        now = int(time.time()) if now is None else now
        with self.session(connection) as db:
            p = db.execute(
                "SELECT failures FROM products WHERE id=?", (pid,)
            ).fetchone()
            if not p:
                return
            delay = max(
                min(86400, max(5, interval) * 2 ** min(p["failures"], 7)),
                error.retry_after,
            )
            db.execute(
                "UPDATE products SET last_attempt=?,next_check=?,failures=failures+1,status=?,issue=? WHERE id=?",
                (
                    now,
                    now + delay,
                    "Нужна ручная проверка" if error.code == "access" else "Ошибка",
                    str(error)[:400],
                    pid,
                ),
            )
            db.execute(
                "INSERT INTO checks(product_id,checked_at,ok,reason) VALUES(?,?,0,?)",
                (pid, now, str(error)[:400]),
            )

    def history(self, pid):
        with self.db() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM history WHERE product_id=? ORDER BY id DESC LIMIT 200",
                    (pid,),
                )
            ]

    def queue(self, *, states=None, limit=None, due_at=None):
        query = "SELECT o.*,p.name,p.url,p.tag,p.market,p.price current_price,p.status current_status,p.failures current_failures,p.last_success,p.last_attempt,p.enabled,p.below,p.generation current_generation,COALESCE(p.custom_threshold,t.threshold) current_threshold FROM outbox o JOIN products p ON p.id=o.product_id JOIN tags t ON t.name=p.tag"
        params = []
        if states is not None:
            if not states:
                return []
            query += " WHERE o.state IN (" + ",".join("?" for _ in states) + ")"
            params.extend(states)
        if due_at is not None:
            query += (" AND " if states else " WHERE ") + "o.next_try<=?"
            params.append(due_at)
        query += " ORDER BY o.id DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(max(0, int(limit)))
        with self.db() as db:
            return [dict(r) for r in db.execute(query, params)]

    def delivery(self, oid, state, error="", delay=0):
        now = int(time.time())
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            event = db.execute("SELECT * FROM outbox WHERE id=?", (oid,)).fetchone()
            if not event:
                return
            db.execute(
                "UPDATE outbox SET state=?,error=?,next_try=?,attempts=attempts+1 WHERE id=?",
                (state, error[:300], now + delay, oid),
            )
            if state == "sent":
                cursor = db.execute(
                    "UPDATE products SET alert_price=? WHERE id=? AND generation=? AND below=1 AND COALESCE(custom_threshold,(SELECT threshold FROM tags WHERE name=products.tag))=?",
                    (
                        event["price"],
                        event["product_id"],
                        event["generation"],
                        event["threshold"],
                    ),
                )
                if cursor.rowcount:
                    self._plan_alert(db, event["product_id"], now)

    def claim_notification(self, oid):
        # Browser results and owner commands may change the rule during Telegram I/O.
        now = int(time.time())
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT o.*,p.name,p.url,p.tag,p.market,p.price current_price,p.status current_status,p.failures current_failures,p.last_success,p.last_attempt,p.enabled,p.below,p.generation current_generation,COALESCE(p.custom_threshold,t.threshold) current_threshold FROM outbox o JOIN products p ON p.id=o.product_id JOIN tags t ON t.name=p.tag WHERE o.id=?",
                (oid,),
            ).fetchone()
            if (
                not row
                or row["state"] not in ("pending", "blocked")
                or row["next_try"] > now
            ):
                return None
            if (
                not row["enabled"]
                or not row["below"]
                or row["generation"] != row["current_generation"]
                or row["threshold"] != row["current_threshold"]
            ):
                db.execute(
                    "UPDATE outbox SET state='cancelled',error='Условие больше не действует' WHERE id=?",
                    (oid,),
                )
                return None
            if (
                row["previous_price"] is not None
                and row["previous_price"] - row["current_price"] < REPEAT_DROP
            ):
                db.execute(
                    "UPDATE outbox SET state='cancelled',error='Снижение меньше 15 ₽' WHERE id=?",
                    (oid,),
                )
                return None
            monitoring = db.execute(
                "SELECT value FROM settings WHERE key='monitoring'"
            ).fetchone()
            if (
                (monitoring and monitoring[0] != "1")
                or not row["last_success"]
                or now - row["last_success"] > 900
                or row["current_failures"]
                or row["current_status"] not in CURRENT_PRICE_STATUSES
            ):
                return None
            db.execute(
                "UPDATE outbox SET state='sending',attempts=attempts+1,next_try=?,price=? WHERE id=?",
                (now, row["current_price"], oid),
            )
            return dict(row)

    def recover(self):
        with self.db() as db:
            db.execute(
                "UPDATE outbox SET state='uncertain',error='Программа завершилась во время отправки; проверьте группу' WHERE state='sending'"
            )

    def backup(self, destination=None):
        if destination is None:
            folder = self.directory / "backups"
            folder.mkdir(exist_ok=True)
            destination = folder / f"prices-{datetime.now():%Y%m%d-%H%M%S-%f}.sqlite3"
        destination = Path(destination)
        if destination.exists() or destination.resolve() == self.path.resolve():
            raise ValueError("Выберите новый файл резервной копии")
        with self.db() as source:
            target = sqlite3.connect(destination)
            try:
                source.backup(target)
            finally:
                target.close()
        if destination.parent == self.directory / "backups":
            for old in sorted(destination.parent.glob("prices-*.sqlite3"))[:-14]:
                old.unlink()
        return destination
