import tempfile
import time
import unittest
from unittest.mock import patch, AsyncMock
from paintwatch.bridge import BrowserBridge
from paintwatch.control import TelegramControl
from paintwatch.domain import parse_ref
from paintwatch.runtime import Limits, ResourceSampler, Resources, resource_summary
from paintwatch.store import Store


class ResourceTests(unittest.TestCase):
    def test_real_sampler_and_missing_values(self):
        sampler = ResourceSampler()
        self.assertIsNone(sampler.read().cpu)
        data = sampler.read()
        self.assertGreater(data.total, 0)
        self.assertTrue(0 <= data.cpu <= 100)
        self.assertIn("Chrome", resource_summary(data, 1234))
        with patch("paintwatch.runtime.psutil.virtual_memory", side_effect=OSError):
            self.assertIsNone(sampler.read().cpu)
            self.assertIn("—", resource_summary(sampler.read(), 0))

    def test_feedback_hysteresis_rate_and_manual_cap(self):
        # Cross a power of two during the run. Subtracting the two monotonic
        # timestamps at a 15s deadline can round the elapsed time down.
        with patch("paintwatch.runtime.time.monotonic", return_value=290.002):
            guard = Limits()
            auto = {"parallelism": "16", "auto_parallelism": "1"}
            self.assertEqual(guard.capacity(auto), 12)

        def window(cpu, free, count):
            start = guard.last_change
            for t in [5, 10, 15]:
                guard.update(
                    Resources(cpu, 100, free, 10),
                    now=start + t,
                    eligible=100,
                    active=8,
                    recent=[(0, True)] * count,
                )
            return guard.capacity(auto)

        self.assertEqual(window(96, 40, 20), 10)
        self.assertEqual(window(80, 40, 20), 10)
        self.assertEqual(window(50, 40, 20), 11)
        self.assertEqual(window(50, 40, 9), 9)
        self.assertEqual(window(50, 5, 9), 7)
        for i in range(10):
            window(99, 35, 10)
        self.assertEqual(guard.current, 1)
        for i in range(22):
            window(40, 60, 10)
        self.assertEqual(guard.current, 16)
        auto["auto_parallelism"] = "0"
        self.assertEqual(window(99, 3, 10), 16)
        self.assertEqual(window(99, 3, 10), 16)

    def test_no_spurious_changes_on_idle_missing_or_insufficient_samples(self):
        guard = Limits()
        guard.capacity({"parallelism": "8", "auto_parallelism": "1"})
        for i, data in enumerate(
            [Resources(100, 100, 1, 10), Resources(), Resources(99, 100, 10, 10)]
        ):
            guard.update(
                data, now=guard.last_change + 15 + i, eligible=2, active=2, recent=[]
            )
        self.assertEqual(guard.current, 8)
        guard.update(data, now=guard.last_change + 20, eligible=0, active=0, recent=[])
        self.assertFalse(guard.stalled)
        self.assertEqual(guard.current, 8)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.store.add(
            [parse_ref(str(i), "wb" if i % 2 else "ozon") for i in range(1, 30)],
            "",
            "#arton",
        )
        self.store.configure({"parallelism": 20, "monitoring": 1, "owner_id": 123})
        self.bridge = BrowserBridge(self.store, "fixture")

    def test_shared_limit_and_reduction_preserve_live_jobs(self):
        self.assertEqual(self.bridge.status()["parallelism"], 20)
        self.store.configure({"auto_parallelism": 1})
        self.assertEqual(self.bridge.status()["parallelism"], 12)
        for i in range(12):
            self.assertIsNotNone(self.bridge.job("one", i))
        self.assertIsNone(self.bridge.job("two", 0))
        self.assertEqual(self.bridge.status()["active_by_market"], {"wb": 6, "ozon": 6})
        for i in range(3):
            self.bridge.limits.last_change = time.monotonic() - 16
            self.bridge.observe(Resources(97, 100, 60, 15))
        status = self.bridge.status()
        self.assertEqual(
            (status["active"], status["parallelism"], status["maximum"]), (12, 10, 20)
        )
        self.assertIsNone(self.bridge.job("two", 0))
        self.store.configure({"auto_parallelism": 0})
        self.assertIsNotNone(self.bridge.job("two", 0))

    def test_recovery_is_scoped_and_cannot_commit_late_results(self):
        self.store.stop_monitoring()
        self.store.request_scan()
        self.store.request_single_check(1)
        lost = self.bridge.job("profile", 0, "previous")
        self.bridge.job("profile", 1, "current")
        self.bridge.job("other", 0, "previous")
        self.assertEqual(self.bridge.reclaim_worker("profile", "previous"), 1)
        self.assertEqual(self.bridge.reclaim_worker("profile", "previous"), 0)
        self.assertEqual(self.bridge.status()["active"], 2)
        self.assertIsNotNone(self.store.manual_request(lost["id"]))
        self.assertEqual(self.store.product(lost["id"])["failures"], 0)
        again = self.bridge.job("profile", 0, "current")
        self.assertEqual(again["id"], lost["id"])
        self.assertNotEqual(again["lease"], lost["lease"])
        with self.assertRaises(ValueError):
            self.bridge.result(lost)
        self.assertEqual(self.bridge.status()["active"], 3)
        self.assertEqual(self.bridge.status()["recovered"], 1)

    async def test_idle_alert_requires_ready_jobs_and_respects_setting_and_throttle(
        self,
    ):
        telegram = TelegramControl(self.store, None, self.bridge)
        api = AsyncMock()
        self.bridge.observe(Resources())
        self.bridge.limits.idle_since = time.monotonic() - 181
        self.assertTrue(self.bridge.observe(Resources()))
        self.assertTrue(self.bridge.status()["stalled"])
        self.store.configure({"notify_stalls": 0})
        await telegram.alert(api)
        api.send.assert_not_awaited()
        self.store.configure({"notify_stalls": 1})
        await telegram.alert(api)
        await telegram.alert(api)
        api.send.assert_awaited_once()
        self.assertEqual(api.send.call_args.args[0], 123)
        self.assertIn("3 минуты", api.send.call_args.args[1])
        for market in ("wb", "ozon"):
            self.store.cooldown(market, int(time.time()) + 300, "access")
        self.assertEqual(self.bridge.status()["idle_seconds"], 0)
        self.bridge.observe(Resources())
        self.assertFalse(self.bridge.status()["stalled"])
        self.assertEqual(self.bridge.idle_seconds(), 0)

    def test_market_pauses_and_verification_do_not_reserve_slots(self):
        self.store.configure({"auto_parallelism": 1})
        self.bridge.set_verification("wb", True)
        self.store.cooldown("wb", int(time.time()) + 600, "access")
        self.assertEqual(self.bridge.status()["verification"], ["wb"])
        self.assertTrue(
            all(self.bridge.job("c", i)["market"] == "ozon" for i in range(12))
        )
        self.bridge.set_verification("wb", False)
        self.assertFalse(self.bridge.status()["verification"])
        self.assertIn("wb", self.bridge.status()["paused_markets"])
