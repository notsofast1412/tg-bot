import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from paintwatch.bridge import BrowserBridge
from paintwatch.control import TelegramControl
from paintwatch.domain import parse_ref
from paintwatch.recovery import ChromeRecovery, ChromeTarget, ExtensionLink
from paintwatch.store import Store
from paintwatch.telegram import TelegramError


class LinkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(directory.name)
        self.store.add([parse_ref("123", "wb")], "", "#arton")
        self.store.configure(
            {"monitoring": 1, "owner_id": 123, "chat_id": -1001, "auto_open_chrome": 0}
        )
        self.api = AsyncMock()
        self.bridge = BrowserBridge(self.store, "fixture")
        self.control = TelegramControl(self.store, None, self.bridge)

    async def tick(self, now, *, touch=False):
        with (
            patch("time.monotonic", return_value=now),
            patch("time.time", return_value=1900000000 + now),
        ):
            if touch:
                self.bridge.touch()
            self.bridge.link.sample(
                now, self.store.needs_chrome(require_autostart=False)
            )
            await self.control.alert(self.api, "fixture")

    async def loss(self):
        await self.tick(100, touch=True)
        for now in (130, 160, 189):
            await self.tick(now)
        self.api.send.assert_not_awaited()
        await self.tick(190)

    async def test_one_private_alert_and_authenticated_recovery_even_after_restart(
        self,
    ):
        await self.loss()
        await self.tick(215)
        self.api.send.assert_awaited_once()
        self.assertEqual(self.api.send.await_args.args[0], 123)
        self.assertIn("потеряна", self.api.send.await_args.args[1])
        self.bridge = BrowserBridge(self.store, "fixture")
        self.control = TelegramControl(self.store, None, self.bridge)
        for now in (220, 250, 280, 310):
            await self.tick(now)
        self.api.send.assert_awaited_once()
        await self.tick(312, touch=True)
        await self.tick(314, touch=True)
        self.assertEqual(self.api.send.await_count, 2)
        self.assertEqual(self.api.send.await_args.args[0], 123)
        self.assertIn("восстановлена", self.api.send.await_args.args[1])
        self.assertIn("3 мин 32 с", self.api.send.await_args.args[1])

    async def test_no_alert_for_unpaired_stopped_disabled_or_vm_sleep(self):
        for now in (100, 130, 160, 190):
            await self.tick(now)
        await self.tick(200, touch=True)
        await self.tick(900)
        self.store.stop_monitoring()
        for now in (930, 960, 990, 1020):
            await self.tick(now)
        self.store.configure({"monitoring": 1, "notify_extension": 0})
        for now in (1030, 1060, 1090, 1120):
            await self.tick(now)
        await self.tick(1130, touch=True)
        self.api.send.assert_not_awaited()

    async def test_known_rejection_retries_and_unknown_result_is_not_duplicated(self):
        self.api.send.side_effect = [
            TelegramError("reject", delay=15),
            TelegramError("timeout", uncertain=True),
            None,
        ]
        with self.assertRaises(TelegramError):
            await self.loss()
        await self.tick(204)
        self.api.send.assert_awaited_once()
        with self.assertRaises(TelegramError):
            await self.tick(205)
        await self.tick(210)
        self.assertEqual(self.api.send.await_count, 2)
        await self.tick(211, touch=True)
        self.assertIn("восстановлена", self.api.send.await_args.args[1])


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.watch = ChromeRecovery()
        self.store = Mock()
        self.store.needs_chrome.return_value = True
        self.store.setting.return_value = "1"
        self.stopped = threading.Event()
        self.link = ExtensionLink()
        self.link.contact = 1000
        self.enterContext(patch("paintwatch.recovery.sys.platform", "win32"))
        self.current = self.enterContext(patch.object(ChromeTarget, "current"))
        self.window = self.current.return_value

    def tick(self, *times):
        for stamp in times:
            with patch("time.monotonic", return_value=stamp):
                self.watch.tick(self.store, self.link, self.stopped)

    def test_closes_once_after_timeout_only_for_identical_window_and_waits_before_force(
        self,
    ):
        self.tick(1000, 1030, 1060, 1090, 1119)
        self.window.request_close.assert_not_called()
        self.tick(1120, 1134)
        self.window.request_close.assert_called_once()
        self.window.close_if_hung.assert_not_called()
        self.tick(1135, 1150, 1180)
        self.window.close_if_hung.assert_called_once()
        self.link.contact = 1190
        self.tick(1190, 1220, 1250, 1280, 1310)
        self.window.request_close.assert_called_once()

    def test_resumed_contact_aborts_force_and_inactive_setting_cannot_close(self):
        self.store.setting.return_value = "0"
        self.tick(1000, 1030, 1060, 1090, 1120)
        self.current.assert_not_called()
        self.store.setting.return_value = "1"
        self.link.contact = 1130
        self.tick(1130, 1160, 1190, 1220, 1250)
        self.window.request_close.assert_called_once()
        self.link.contact = 1264
        self.tick(1265, 1280)
        self.window.close_if_hung.assert_not_called()

    def test_changed_window_stopped_worker_and_missing_original_contact_are_safe(self):
        self.tick(1000, 1030, 1060, 1090)
        self.current.return_value = Mock()
        self.tick(1120)
        self.window.request_close.assert_not_called()
        self.current.return_value.request_close.assert_not_called()
        self.current.return_value = self.window
        self.link.contact = 1130
        self.tick(1130, 1160, 1190, 1220)
        self.stopped.set()
        self.tick(1250)
        self.window.request_close.assert_not_called()
        self.watch = ChromeRecovery()
        self.link.contact = None
        self.stopped.clear()
        self.tick(1260)
        self.window.request_close.assert_not_called()

    def test_only_same_hung_process_is_terminated(self):
        target = ChromeTarget(987, 654, 100)
        with (
            patch("paintwatch.recovery.ctypes.WinDLL", create=True) as windows,
            patch("paintwatch.recovery.psutil.Process") as lookup,
        ):
            process = lookup.return_value
            process.create_time.return_value = 200
            windows.return_value.IsHungAppWindow.return_value = True
            self.assertFalse(target.close_if_hung())
            process.create_time.return_value = 100
            windows.return_value.IsHungAppWindow.return_value = False
            self.assertFalse(target.close_if_hung())
            process.kill.assert_not_called()
            windows.return_value.IsHungAppWindow.return_value = True
            self.assertTrue(target.close_if_hung())
            process.kill.assert_called_once()
            lookup.assert_called_with(654)
