import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from paintwatch.domain import Snapshot, parse_ref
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


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(
        sys.platform == "win32" and os.getenv("PAINTWATCH_TEST_BROWSER"),
        "Windows Chrome required",
    )
    async def test_visible_chrome_window_is_detected_and_closure_is_observed(self):
        from playwright.async_api import async_playwright
        from paintwatch.platform import chrome_window_open

        if chrome_window_open():
            self.skipTest("Another Chrome window is already open")
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                executable_path=os.environ["PAINTWATCH_TEST_BROWSER"], headless=False
            )
            try:
                await browser.new_page()
                self.assertTrue(chrome_window_open())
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
