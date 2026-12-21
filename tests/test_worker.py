import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from paintwatch.domain import PriceError, Snapshot, parse_ref
from paintwatch.platform import SecretStore
from paintwatch.store import Store
from paintwatch.worker import Worker


class ChromeRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(directory.name)
        self.store.add([parse_ref("196525150", "ozon")], "Paint", "#arton")
        self.pid = self.store.products()[0]["id"]
        self.store.configure({"monitoring": 1})
        self.worker = Worker(self.store, SecretStore(directory.name), bridge=object())
        self.enterContext(patch("paintwatch.worker.sys.platform", "win32"))
        self.window = self.enterContext(
            patch("paintwatch.worker.chrome_window_open", return_value=False)
        )
        self.launch = self.enterContext(patch("paintwatch.worker.open_normal_browser"))

    def check(self, now):
        with patch("paintwatch.worker.time.monotonic", return_value=now):
            self.worker.check_chrome()

    def test_closed_window_reopens_and_lost_extension_never_duplicates_windows(self):
        self.window.return_value = True
        self.check(0)
        self.check(100)
        self.window.return_value = False
        self.check(105)
        self.check(110)
        self.launch.assert_not_called()
        self.check(115)
        self.launch.assert_called_once_with("about:blank")
        self.check(170)
        self.assertEqual(self.launch.call_count, 1)
        self.window.return_value = True
        self.check(175)
        self.check(250)
        self.assertEqual(self.launch.call_count, 1)
        self.window.return_value = False
        self.check(255)
        self.check(265)
        self.assertEqual(self.launch.call_count, 2)

    def test_shutdown_pause_disabled_products_and_manual_checks(self):
        self.store.enable(self.pid, False)
        self.check(0)
        self.check(20)
        self.store.stop_monitoring()
        self.store.enable(self.pid, True)
        self.check(30)
        self.check(50)
        self.window.assert_not_called()
        self.store.request_single_check(self.pid)
        self.check(60)
        self.check(70)
        self.launch.assert_called_once()
        self.store.stop_monitoring()
        self.check(140)
        self.store.configure({"monitoring": 1})
        self.check(150)
        self.worker.stop()
        self.check(170)
        self.assertEqual(self.launch.call_count, 1)

    def test_disable_during_grace_period_and_recover_from_launch_failure(self):
        self.check(0)
        self.store.configure({"auto_open_chrome": 0})
        self.check(15)
        self.store.configure({"auto_open_chrome": 1, "collector": "playwright"})
        self.check(35)
        self.launch.assert_not_called()
        self.store.configure({"collector": "extension"})
        self.launch.side_effect = OSError("Missing Chrome")
        self.check(40)
        self.check(50)
        self.assertEqual(self.worker.events.get_nowait()[0], "status")
        self.assertEqual(self.store.setting("monitoring"), "1")
        self.launch.side_effect = None
        self.check(105)
        self.assertEqual(self.launch.call_count, 1)
        self.check(110)
        self.assertEqual(self.launch.call_count, 2)


class SiteVerificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(directory.name)
        self.worker = Worker(self.store, SecretStore(directory.name))
        for market in ("wb", "ozon"):
            self.store.cooldown(market, int(time.time()) + 300, "access")

    async def test_open_without_products_never_resumes_either_market(self):
        with patch("paintwatch.worker.open_normal_browser") as launch:
            for market, url in (
                ("ozon", "https://www.ozon.ru/"),
                ("wb", "https://www.wildberries.ru/"),
            ):
                await self.worker.command(None, "open_site", market)
                launch.assert_called_once_with(url)
                launch.reset_mock()
            with self.assertRaises(ValueError):
                await self.worker.command(None, "open_site", "https://example.org")
            launch.assert_not_called()
        for market in ("wb", "ozon"):
            self.assertGreater(
                int(self.store.setting(f"cooldown_{market}")), time.time()
            )

    async def test_resume_only_enabled_access_failures_on_requested_site(self):
        self.store.add(
            [parse_ref(str(n), "wb") for n in range(100, 105)]
            + [parse_ref("105", "ozon")],
            "Paint",
            "#arton",
        )
        ids = {int(p["article"]): p["id"] for p in self.store.products()}
        for n in (100, 101, 102, 105):
            self.store.failure(ids[n], PriceError("CAPTCHA", code="access"), 500)
        self.store.enable(ids[102], False)
        self.store.failure(ids[103], PriceError("Timeout"), 500)
        self.store.record(
            ids[104],
            Snapshot(parse_ref("104", "wb"), "Paint", None, available=False),
            500,
        )
        before = {n: self.store.product(pid)["next_check"] for n, pid in ids.items()}
        await self.worker.command(None, "resume_site", "wb")
        self.assertEqual(self.store.setting("cooldown_wb"), "0")
        self.assertGreater(int(self.store.setting("cooldown_ozon")), time.time())
        for n, pid in ids.items():
            self.assertEqual(
                self.store.product(pid)["next_check"],
                0 if n in (100, 101) else before[n],
            )
        self.assertEqual(self.store.setting("monitoring", "0"), "0")
        await self.worker.command(None, "resume_site", "ozon")
        self.assertEqual(self.store.product(ids[105])["next_check"], 0)

    async def test_manual_site_confirmation_keeps_http_429_and_schedule(self):
        self.store.add([parse_ref("123", "ozon")], "Paint", "#arton")
        pid = self.store.products()[0]["id"]
        self.store.failure(pid, PriceError("CAPTCHA", code="access"), 500)
        before = self.store.product(pid)["next_check"]
        until = int(time.time()) + 1200
        self.store.cooldown("ozon", until, "rate_limit")
        with self.assertRaisesRegex(ValueError, "429"):
            await self.worker.command(None, "resume_site", "ozon")
        self.assertEqual(self.store.setting("cooldown_ozon"), str(until))
        self.assertEqual(self.store.product(pid)["next_check"], before)


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(
        sys.platform == "win32" and os.getenv("PAINTWATCH_TEST_BROWSER"),
        "Windows Chrome required",
    )
    async def test_visible_chrome_window_is_detected_and_closure_is_observed(self):
        from playwright.async_api import async_playwright
        from paintwatch.platform import chrome_window_open, extension_directory
        from paintwatch.recovery import ChromeTarget

        if chrome_window_open():
            self.skipTest("Another Chrome window is already open")
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                executable_path=os.environ["PAINTWATCH_TEST_BROWSER"], headless=False
            )
            try:
                page = await browser.new_page()
                self.assertTrue(chrome_window_open())
                self.assertIsNone(ChromeTarget.current())
                await page.goto((extension_directory() / "idle.html").as_uri())
                binary = Path(os.environ["PAINTWATCH_TEST_BROWSER"]).as_posix().lower()
                if binary.endswith("/google/chrome/application/chrome.exe"):
                    for _ in range(20):
                        if ChromeTarget.current():
                            break
                        await page.wait_for_timeout(100)
                    self.assertIsNotNone(ChromeTarget.current())
                    second = await browser.new_page()
                    await second.bring_to_front()
                    self.assertIsNone(ChromeTarget.current())
            finally:
                await browser.close()
            self.assertFalse(chrome_window_open())

    async def test_extension_mode_does_not_launch_controlled_browser(self):
        from unittest.mock import Mock

        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            store.add([parse_ref("196525150", "ozon")], "Paint", "#arton")
            store.configure({"monitoring": 1})
            bridge = Mock()
            collector = AsyncMock()
            worker = Worker(store, SecretStore(directory), bridge=bridge)

            async def finish(*args):
                worker.stop()

            with (
                patch("paintwatch.worker.BrowserCollector", return_value=collector),
                patch("paintwatch.worker.deliver", side_effect=finish),
            ):
                await worker.run()
            collector.fetch.assert_not_awaited()
            collector.open.assert_not_awaited()
            bridge.start.assert_called_once()
            bridge.close.assert_called_once()

    async def test_legacy_wb_collector_cannot_publish_an_ordinary_price_as_wallet_price(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            ref = parse_ref("708052242", "wb")
            store.add([ref], "Paint", "#arton")
            store.configure({"monitoring": 1, "collector": "playwright"})
            collector = AsyncMock()
            collector.fetch.return_value = Snapshot(ref, "Paint", 27000)
            worker = Worker(store, SecretStore(directory))

            async def finish(*args):
                worker.stop()

            with (
                patch("paintwatch.worker.BrowserCollector", return_value=collector),
                patch("paintwatch.worker.deliver", side_effect=finish),
            ):
                await worker.run()
            collector.fetch.assert_not_awaited()
            self.assertIsNone(store.products()[0]["price"])
            self.assertEqual(store.queue(), [])
            self.assertIn("WB Кошельком", store.products()[0]["issue"])

    async def test_scheduler_records_price_and_respects_restart_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            ref = parse_ref("196525150", "ozon")
            store.add([ref], "Paint", "#arton")
            store.configure({"monitoring": 1, "collector": "playwright"})
            vault = SecretStore(directory)
            collector = AsyncMock()
            collector.fetch.return_value = Snapshot(ref, "Paint", 35000)
            worker = Worker(store, vault)

            async def sent(*args):
                worker.stop()

            with (
                patch("paintwatch.worker.BrowserCollector", return_value=collector),
                patch("paintwatch.worker.deliver", side_effect=sent),
            ):
                await worker.run()
            self.assertEqual(store.products()[0]["price"], 35000)
            self.assertEqual(len(store.queue()), 1)
            collector.close.assert_awaited_once()
            collector.fetch.reset_mock()
            worker = Worker(store, vault)
            with (
                patch("paintwatch.worker.BrowserCollector", return_value=collector),
                patch("paintwatch.worker.deliver", side_effect=sent),
            ):
                await worker.run()
            collector.fetch.assert_not_awaited()
            self.assertEqual(len(store.queue()), 1)
