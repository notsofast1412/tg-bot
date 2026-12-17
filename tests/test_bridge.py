import http.client
import json
import tempfile
import time
import unittest
from unittest.mock import patch

from paintwatch.bridge import BrowserBridge
from paintwatch.domain import parse_ref
from paintwatch.store import Store


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.store.add([parse_ref("196525150", "ozon")], "Paint", "#arton")
        self.store.configure({"monitoring": 1})
        self.bridge = BrowserBridge(self.store, "fixture-pairing-key", port=0)
        self.bridge.start()

    def tearDown(self):
        self.bridge.close()
        self.temp.cleanup()

    def call(
        self, path, body=None, auth="fixture-pairing-key", origin=None, browser="chrome"
    ):
        client = http.client.HTTPConnection("127.0.0.1", self.bridge.port, timeout=5)
        headers = {
            "Authorization": f"Bearer {auth}",
            "Content-Type": "application/json",
        }
        if browser:
            headers["X-PaintWatch-Browser"] = browser
        if origin:
            headers["Origin"] = origin
        try:
            client.request(
                "POST" if body is not None else "GET",
                path,
                json.dumps(body).encode() if body is not None else None,
                headers,
            )
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_auth_origin_and_loopback_binding(self):
        self.assertEqual(self.bridge.server.server_address[0], "127.0.0.1")
        self.assertEqual(self.call("/v1/status", auth="wrong")[0], 403)
        self.assertEqual(self.call("/v1/status", origin="https://www.ozon.ru")[0], 403)
        self.assertEqual(
            self.call("/v1/status", origin="chrome-extension://" + "a" * 32)[0], 200
        )

    def test_lease_price_and_replay_protection(self):
        status, result = self.call(
            "/v1/next", {"protocol": 2, "client": "fixture", "slot": 0}
        )
        self.assertEqual(status, 200)
        job = result["job"]
        self.assertIsNone(
            self.call("/v1/next", {"protocol": 2, "client": "fixture", "slot": 0})[1][
                "job"
            ]
        )
        payload = {
            "id": job["id"],
            "lease": job["lease"],
            "url": job["url"],
            "kind": "visible",
            "name": "Краска",
            "price": 35000,
            "price_kind": "ozon_card",
            "currency": "RUB",
        }
        self.assertEqual(self.call("/v1/result", payload)[0], 200)
        self.assertEqual(self.store.products()[0]["price"], 35000)
        self.assertEqual(len(self.store.queue()), 1)
        self.assertEqual(self.call("/v1/result", payload)[0], 409)
        self.assertEqual(len(self.store.history(job["id"])), 1)

    def test_only_chrome_can_claim_jobs(self):
        claim = {"protocol": 2, "client": "old", "slot": 0}
        for browser in (None, "msedge", "zephium"):
            self.assertEqual(self.call("/v1/next", claim, browser=browser)[0], 403)
        self.assertIsNotNone(self.call("/v1/next", claim)[1]["job"])

    def test_upgrade_requeues_native_job_and_keeps_card_history(self):
        from paintwatch.domain import Snapshot

        ref = parse_ref("969829335", "wb")
        self.store.add([ref], "Краска", "#arton")
        pid = next(p["id"] for p in self.store.products() if p["market"] == "wb")
        self.store.record(pid, Snapshot(ref, "Краска", 53100), 600)
        history = self.store.history(pid)
        self.assertEqual(len(history), 1)
        self.store.request_single_check(pid)
        old_job = self.bridge.job()
        self.assertEqual(old_job["id"], pid)
        old_job["staging_url"] = "http://127.0.0.1:18765/old"
        with self.store.db() as db:
            db.execute(
                "CREATE TABLE zephium_tabs(marker TEXT PRIMARY KEY, client TEXT)"
            )
            db.execute("UPDATE check_jobs SET payload=?", (json.dumps(old_job),))
        self.store.configure({"monitor_browser": "zephium", "parallelism": 23})
        upgraded = Store(self.temp.name)
        self.assertEqual(upgraded.history(pid), history)
        self.assertEqual(upgraded.product(pid)["price"], 53100)
        self.assertEqual(upgraded.parallelism(), 23)
        self.assertIsNotNone(upgraded.manual_request(pid))
        self.assertEqual(self.bridge.status()["active"], 0)
        self.assertEqual(self.bridge.job()["id"], pid)
        Store(self.temp.name)
        self.assertEqual(self.bridge.status()["active"], 1)

    def test_single_card_while_stopped_is_idempotent_and_prioritized(self):
        self.store.stop_monitoring()
        self.store.add([parse_ref("2", "ozon")], "Вторая", "#arton")
        pid = max(p["id"] for p in self.store.products())
        self.assertTrue(self.store.request_single_check(pid))
        request = self.store.manual_request(pid)
        self.assertTrue(self.store.request_single_check(pid))
        self.assertEqual(request, self.store.manual_request(pid))
        self.assertEqual(self.bridge.status()["manual"], 1)
        job = self.bridge.job()
        self.assertEqual(job["id"], pid)
        self.bridge.result(
            {
                **job,
                "kind": "visible",
                "name": "Краска",
                "price": 268300,
                "currency": "RUB",
                "price_kind": "ozon_card",
            }
        )
        self.assertEqual(self.bridge.status()["manual"], 0)
        self.assertIsNone(self.bridge.job())
        self.assertEqual(self.store.setting("monitoring"), "0")
        self.store.request_scan()
        self.store.request_single_check(pid)
        self.assertEqual(self.bridge.job()["id"], pid)
        self.store.enable(pid, False)
        self.assertFalse(self.store.request_single_check(pid))

    def test_wrong_price_kind_or_wrong_card_never_updates_price(self):
        job = self.bridge.job()
        self.bridge.result(
            {
                "id": job["id"],
                "lease": job["lease"],
                "url": job["url"],
                "kind": "visible",
                "name": "Краска",
                "price": 35000,
                "currency": "RUB",
                "price_kind": "ordinary",
            }
        )
        self.assertIsNone(self.store.products()[0]["price"])
        self.store.resume_after_verification(job["id"])
        with patch("paintwatch.bridge.time.time", return_value=time.time() + 4):
            job = self.bridge.job()
        self.bridge.result(
            {
                "id": job["id"],
                "lease": job["lease"],
                "url": "https://www.ozon.ru/product/1/",
                "kind": "visible",
                "name": "Other",
                "price": 35000,
                "currency": "RUB",
                "price_kind": "ozon_card",
            }
        )
        self.assertIsNone(self.store.products()[0]["price"])
        self.assertEqual(self.store.queue(), [])

    def test_both_markets_share_limit_then_healthy_market_takes_released_slots(self):
        self.store.configure({"parallelism": 5})
        for market in ("ozon", "wb"):
            self.store.add(
                [parse_ref(str(i), market) for i in range(1, 20)], "", "#arton"
            )
        for blocked, healthy in (("ozon", "wb"), ("wb", "ozon")):
            with self.subTest(blocked=blocked):
                jobs = [self.bridge.job(slot=i) for i in range(5)]
                counts = self.bridge.status()["active_by_market"]
                self.assertEqual(sorted(counts.values()), [2, 3])
                self.assertIsNone(self.bridge.job("other", 0))
                for slot, job in enumerate(jobs):
                    if job["market"] == blocked:
                        self.bridge.result({**job, "error": "Капча", "code": "access"})
                        jobs[slot] = self.bridge.job(slot=slot)
                        self.assertEqual(jobs[slot]["market"], healthy)
                self.assertEqual(self.bridge.status()["active_by_market"][healthy], 5)
                self.assertEqual(self.bridge.status()["paused_markets"], [blocked])
                self.assertIsNone(self.bridge.job("other", 0))
                for job in jobs:
                    self.bridge.result(
                        {**self.visible(job), "price_kind": job["price_kind"]}
                    )
                self.store.cooldown(blocked, 0, "")

    def test_one_slot_alternates_and_uses_available_market_during_manual_scan(self):
        self.store.configure({"monitoring": 0, "parallelism": 1})
        for market in ("wb", "ozon"):
            self.store.add(
                [parse_ref(str(i), market) for i in range(1, 5)], "", "#arton"
            )
        self.store.request_scan()
        seen = []
        for _ in range(4):
            job = self.bridge.job()
            seen.append(job["market"])
            self.bridge.result({**self.visible(job), "price_kind": job["price_kind"]})
        self.assertEqual(seen[::2], ["wb", "wb"])
        self.assertEqual(seen[1::2], ["ozon", "ozon"])
        self.store.cooldown("wb", int(time.time()) + 1000, "access")
        while job := self.bridge.job():
            self.assertEqual(job["market"], "ozon")
            self.bridge.result(self.visible(job))
        self.assertEqual(self.bridge.status()["manual"], 2)
        self.store.cooldown("wb", 0, "")
        self.assertEqual(self.bridge.job()["market"], "wb")

    def test_access_pause_and_stopped_monitoring(self):
        job = self.bridge.job()
        self.bridge.result(
            {
                "id": job["id"],
                "lease": job["lease"],
                "url": job["url"],
                "error": "HTTP 429",
                "code": "rate_limit",
                "retry_after": 1200,
            }
        )
        self.assertGreater(int(self.store.setting("cooldown_ozon")), time.time() + 1100)
        self.assertIsNone(self.bridge.job())
        self.store.configure({"monitoring": 0})
        self.assertIsNone(self.bridge.job())

    def test_malformed_data_records_failure_with_backoff(self):
        job = self.bridge.job()
        self.bridge.result(
            {
                "id": job["id"],
                "lease": job["lease"],
                "url": job["url"],
                "kind": "json",
                "data": {"widgetStates": []},
            }
        )
        p = self.store.products()[0]
        self.assertIsNone(p["price"])
        self.assertGreater(p["next_check"], time.time() + 500)

    def visible(self, job):
        return {
            "id": job["id"],
            "lease": job["lease"],
            "url": job["url"],
            "kind": "visible",
            "name": "Paint",
            "price": 35000,
            "price_kind": "ozon_card",
            "currency": "RUB",
        }

    def test_parallel_http_clients_respect_global_limit_and_unique_products(self):
        from concurrent.futures import ThreadPoolExecutor

        self.store.add([parse_ref(str(n), "ozon") for n in range(1, 201)], "", "#arton")
        self.store.configure({"parallelism": 4, "interval": 0})

        def claim(n):
            return self.call(
                "/v1/next", {"protocol": 2, "client": f"client{n}", "slot": 0}
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(claim, range(8)))
        self.assertTrue(all(code == 200 for code, _ in replies))
        jobs = [reply["job"] for _, reply in replies if reply["job"]]
        self.assertEqual(len(jobs), 4)
        self.assertEqual(len({j["id"] for j in jobs}), 4)
        self.assertEqual(self.bridge.status()["active"], 4)
        # A freed slot can refill while three other cards are still running.
        self.bridge.result(self.visible(jobs[0]))
        replacement = self.bridge.job("replacement", 0)
        self.assertIsNotNone(replacement)
        self.assertNotIn(replacement["id"], {j["id"] for j in jobs})
        self.assertEqual(self.bridge.status()["active"], 4)

    def test_zero_interval_fairly_visits_all_200_products_within_one_second(self):
        self.store.delete(self.store.products()[0]["id"])
        self.store.add([parse_ref(str(n), "ozon") for n in range(1, 201)], "", "#arton")
        self.store.configure({"interval": 0})
        seen = set()
        # Frozen time catches starvation from second-resolution timestamps.
        with patch("time.time", return_value=2000000000):
            for _ in range(200):
                job = self.bridge.job()
                self.assertNotIn(job["id"], seen)
                seen.add(job["id"])
                self.bridge.result(self.visible(job))
            self.assertEqual(len(seen), 200)
            self.assertIsNotNone(self.bridge.job())
        self.assertEqual(len(self.store.queue()), 200)

    def test_recover_without_browser_and_keep_other_market_running(self):
        self.store.configure({"parallelism": 1})
        job = self.bridge.job()
        self.store.add([parse_ref("976676068", "wb")], "", "#arton")
        self.assertEqual(self.bridge.status()["eligible"], 1)
        with patch("time.time", return_value=job["expires"] + 1):
            self.assertEqual(self.bridge.recover_expired(), 1)
            self.assertEqual(self.bridge.recover_expired(), 0)
            product = self.store.product(job["id"])
            self.assertEqual(product["failures"], 1)
            self.assertEqual(product["next_check"] - product["last_attempt"], 10)
            self.assertEqual(self.bridge.job()["market"], "wb")
            self.assertEqual(
                self.bridge.status()["performance"]["by_market"]["ozon"]["failed"], 1
            )
            with self.assertRaises(ValueError):
                self.bridge.result(self.visible(job))

    def test_stop_releases_slots_without_losing_the_last_result(self):
        self.bridge.result(self.visible(self.bridge.job()))
        self.store.request_scan()
        before = self.store.products()[0]
        job = self.bridge.job()
        self.assertEqual(self.store.product(job["id"])["status"], "Проверяется")
        self.store.stop_monitoring()
        self.assertEqual(self.bridge.status()["active"], 0)
        self.assertEqual(self.store.products()[0], before)
        self.store.configure({"monitoring": 1})
        self.store.request_scan()
        new = self.bridge.job()
        with self.assertRaises(ValueError):
            self.bridge.result(self.visible(job))
        self.store.enable(new["id"], False)
        self.assertEqual(self.bridge.status()["active"], 0)
        self.assertEqual(self.store.product(job["id"])["status"], "Проверено")

    def test_missing_wb_wallet_is_not_stock_evidence_even_from_legacy_builds(self):
        self.store.add([parse_ref("969829335", "wb")], "Краска", "#arton")
        pid = self.store.products()[0]["id"]

        def check(**payload):
            self.store.request_single_check(pid)
            job = self.bridge.job()
            self.assertEqual(job["id"], pid)
            self.bridge.result({**job, **payload})
            return self.store.product(pid)

        price = dict(
            kind="visible", name="Краска", currency="RUB", price=90000, seller="23"
        )
        check(**price)
        for kind, delay in [
            ("sold_out", 300),
            ("unconfirmed", 900),
            ("unconfirmed", 900),
        ]:
            check(
                kind=kind,
                evidence="wb_wallet_price_missing",
                availability="out_of_stock" if kind == "sold_out" else None,
            )
            self.store.request_check()
            p = self.store.product(pid)
            self.assertEqual(p["status"], "Цена неизвестна")
            self.assertEqual(p["next_check"] - p["last_attempt"], delay)
            self.assertEqual(p["price"], 90000)
            self.assertFalse(self.store.queue())
        self.assertEqual(check(**price)["failures"], 0)
        p = check(kind="unconfirmed", evidence="wb_wallet_price_missing")
        self.assertEqual(p["next_check"] - p["last_attempt"], 300)
        p = check(
            kind="sold_out",
            evidence="wb_sold_out_purchase_panel",
            availability="out_of_stock",
        )
        self.assertEqual(p["next_check"] - p["last_attempt"], 43200)
        stats = self.bridge.status()["performance"]["by_market"]
        self.assertEqual(
            (stats["wb"]["prices"], stats["wb"]["sold_out"], stats["wb"]["failed"]),
            (2, 1, 4),
        )
        self.assertEqual(stats["ozon"]["completed"], 0)

    def test_expiry_restart_pause_and_deleted_product(self):
        self.store.configure({"interval": 0, "check_timeout": 1})
        job = self.bridge.job()
        restored = BrowserBridge(Store(self.temp.name), "fixture-pairing-key")
        self.assertIsNone(restored.job())
        with patch("time.time", return_value=job["expires"] + 1):
            self.assertIsNone(restored.job())  # Expired product gets failure backoff.
            self.assertEqual(restored.status()["active"], 0)
        with self.assertRaises(ValueError):
            restored.result(self.visible(job))
        p = self.store.product(job["id"])
        self.assertGreater(p["next_check"], job["expires"] + 1)
        self.store.resume_after_verification(job["id"])
        job = self.bridge.job()
        self.store.configure({"monitoring": 0})
        self.bridge.result(self.visible(job))
        self.assertIsNone(self.store.product(job["id"])["price"])
        self.assertEqual(self.bridge.status()["active"], 0)
        self.store.configure({"monitoring": 1})
        self.store.resume_after_verification(job["id"])
        job = self.bridge.job()
        self.store.delete(job["id"])
        self.assertEqual(self.bridge.status()["active"], 0)
        with self.assertRaises(ValueError):
            self.bridge.result(self.visible(job))

    def test_small_interval_and_legacy_protocol(self):
        self.assertEqual(self.call("/v1/next", {})[0], 409)
        self.store.configure({"interval": 1})
        with patch("time.time", return_value=2000000000):
            job = self.bridge.job()
            self.bridge.result(self.visible(job))
            self.assertEqual(self.store.product(job["id"])["next_check"], 2000000001)
            self.assertIsNone(self.bridge.job())
        with patch("time.time", return_value=2000000001):
            self.assertIsNotNone(self.bridge.job())

    def test_parallel_error_cannot_shorten_rate_limit_or_unlock_it_as_captcha(self):
        self.store.add([parse_ref("2", "ozon")], "", "#arton")
        first = self.bridge.job("fixture", 0)
        second = self.bridge.job("fixture", 1)
        for job, code, delay in ((first, "rate_limit", 1200), (second, "access", 0)):
            self.bridge.result(
                {
                    "id": job["id"],
                    "lease": job["lease"],
                    "url": job["url"],
                    "error": code,
                    "code": code,
                    "retry_after": delay,
                }
            )
        self.assertGreater(int(self.store.setting("cooldown_ozon")), time.time() + 1100)
        self.assertEqual(self.store.setting("cooldown_reason_ozon"), "rate_limit")
        with self.assertRaises(ValueError):
            self.store.resume_after_verification(second["id"])

    def test_scan_all_bypasses_schedule_without_starting_periodic_monitoring(self):
        self.store.configure({"monitoring": 0, "interval": 600})
        with self.store.db() as db:
            db.execute("UPDATE products SET next_check=?", (int(time.time()) + 86400,))
        self.assertIsNone(self.bridge.job())
        self.assertEqual(self.store.request_scan(), 1)
        self.assertEqual(
            self.store.request_scan(), 1
        )  # Repeated clicks never duplicate work.
        self.assertTrue(self.bridge.status()["monitoring"])
        self.assertEqual(self.bridge.status()["manual"], 1)
        job = self.bridge.job()
        self.assertIsNone(self.bridge.job("other", 1))
        self.bridge.result(self.visible(job))
        self.assertEqual(self.store.product(job["id"])["price"], 35000)
        self.assertEqual(self.bridge.status()["manual"], 0)
        self.assertFalse(self.bridge.status()["monitoring"])
        self.assertEqual(self.store.setting("monitoring"), "0")
        self.assertIsNone(self.bridge.job())

    def test_scan_prioritizes_manual_products_and_counts_already_running_job_once(self):
        self.store.add([parse_ref("2", "ozon")], "", "#arton")
        job = self.bridge.job()
        self.assertEqual(self.store.request_scan(), 2)
        self.bridge.result(self.visible(job))
        other = self.bridge.job()
        self.assertNotEqual(other["id"], job["id"])
        self.bridge.result(self.visible(other))
        self.assertEqual(self.bridge.status()["manual"], 0)
        self.assertEqual(len(self.store.history(job["id"])), 1)

    def test_manual_scan_respects_market_pause_product_pause_and_stop(self):
        pid = self.store.products()[0]["id"]
        self.store.configure({"monitoring": 0})
        self.store.cooldown("ozon", int(time.time()) + 1200, "rate_limit")
        self.store.request_scan()
        self.assertIsNone(self.bridge.job())
        self.assertEqual(self.bridge.status()["manual"], 1)
        self.store.enable(pid, False)
        self.assertEqual(self.bridge.status()["manual"], 0)
        self.assertEqual(self.store.request_scan(), 0)
        self.store.enable(pid, True)
        self.store.cooldown("ozon", 0, "")
        self.store.request_scan()
        job = self.bridge.job()
        self.store.stop_monitoring()
        self.bridge.result(self.visible(job))
        self.assertIsNone(self.store.product(pid)["price"])
        self.assertEqual(self.bridge.status()["manual"], 0)

    def test_failed_or_expired_manual_scan_finishes_without_infinite_retry(self):
        self.store.configure({"monitoring": 0, "interval": 0})
        self.store.request_scan()
        job = self.bridge.job()
        self.bridge.result(
            {
                "id": job["id"],
                "lease": job["lease"],
                "url": job["url"],
                "error": "No price",
            }
        )
        self.assertEqual(self.bridge.status()["manual"], 0)
        self.assertIsNone(self.bridge.job())
        self.store.request_scan()
        job = self.bridge.job()
        with patch("time.time", return_value=job["expires"] + 1):
            self.assertIsNone(self.bridge.job())
        self.assertEqual(self.bridge.status()["manual"], 0)

    def test_manual_queue_survives_app_restart_and_still_finishes_once(self):
        self.store.configure({"monitoring": 0})
        self.store.request_scan()
        restored = BrowserBridge(Store(self.temp.name), "fixture")
        self.assertEqual(restored.status()["manual"], 1)
        job = restored.job()
        restored.result(self.visible(job))
        self.assertEqual(restored.status()["manual"], 0)
        self.assertIsNone(restored.job())

    def test_wb_wallet_price_is_required_and_non_wallet_or_json_prices_are_rejected(
        self,
    ):
        ref = parse_ref("708052242", "wb")
        self.store.add([ref], "", "#arton")
        with self.store.db() as db:
            db.execute("UPDATE products SET enabled=0 WHERE market='ozon'")
        for kind in ("ordinary", "json", "wallet"):
            job = self.bridge.job()
            self.assertEqual(job["price_kind"], "wb_wallet")
            payload = {
                "id": job["id"],
                "lease": job["lease"],
                "url": job["url"],
                "kind": "visible",
                "name": "Краска",
                "price": 26100,
                "price_kind": "wb_wallet" if kind == "wallet" else "wb_product",
                "currency": "RUB",
            }
            if kind == "json":
                payload.update(
                    kind="json",
                    data={
                        "products": [
                            {"id": 708052242, "sizes": [{"price": {"product": 27000}}]}
                        ]
                    },
                )
            self.bridge.result(payload)
            if kind == "wallet":
                self.assertEqual(self.store.product(job["id"])["price"], 26100)
                self.assertEqual(len(self.store.queue()), 1)
                self.assertIn(
                    "WB Кошельком", self.store.history(job["id"])[0]["source"]
                )
            else:
                self.assertIsNone(self.store.product(job["id"])["price"])
                self.assertEqual(self.store.queue(), [])
                self.store.resume_after_verification(job["id"])
