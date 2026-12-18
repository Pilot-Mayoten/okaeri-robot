import unittest

from okaeri.app import Monitor
from okaeri.config import Config
from okaeri.detector import Observation as O, PingDetector
from okaeri.tracker import Event, Tracker

P, A, U = O.PRESENT, O.ABSENT, O.UNKNOWN


class FakeDetector:
    def __init__(self, seq):
        self.seq = list(seq)

    def observe(self):
        return self.seq.pop(0)


def make_monitor(seq, settle=60):
    cfg = Config(phone_ip="192.168.1.50", startup_settle_sec=settle)
    spoken = []
    mon = Monitor(cfg, FakeDetector(seq), Tracker(600, 2), lambda: spoken.append(1))
    return mon, spoken


def drive(mon, n, step=20):
    return [mon.step(i * step) for i in range(n)]


class MonitorTest(unittest.TestCase):
    def test_reboot_at_home_with_late_phone_reply_is_silent(self):
        # 再起動直後、iPhone がスリープ中で最初の数回は応答しない。その後応答する
        mon, spoken = make_monitor([A, A, P, P, P])
        drive(mon, 5)
        self.assertEqual(spoken, [])
        self.assertEqual(mon.tracker.state.value, "HOME")

    def test_startup_when_truly_away_then_arrival_speaks(self):
        mon, spoken = make_monitor([A] * 5 + [P, P])  # 20秒 x 5 = 100秒で猶予 (60秒) を過ぎる
        drive(mon, 7)
        self.assertEqual(spoken, [1])

    def test_settle_window_starts_when_network_comes_up(self):
        # ネットワークが上がるまでの UNKNOWN は猶予を消費しない
        mon, spoken = make_monitor([U] * 30 + [A, A, P, P])
        drive(mon, 34)
        self.assertEqual(spoken, [])

    def test_arrival_hook_exception_does_not_stop_monitor(self):
        cfg = Config(phone_ip="192.168.1.50", startup_settle_sec=0)

        def boom():
            raise RuntimeError("speaker broke")

        mon = Monitor(cfg, FakeDetector([A, P, P, P]), Tracker(600, 2), boom)
        events = drive(mon, 4)  # 例外が外に出ない
        self.assertIn(Event.ARRIVED, events)


class DetectorTest(unittest.TestCase):
    def make(self, reachable, gateway="192.168.0.1", check_host=""):
        calls = []

        def ping(host, timeout):
            calls.append(host)
            return host in reachable

        det = PingDetector(
            "192.168.1.50", check_host, attempts=3, timeout_sec=2,
            ping_fn=ping, gateway_fn=lambda: gateway,
        )
        return det, calls

    def test_present_skips_network_check(self):
        det, calls = self.make({"192.168.1.50"})
        self.assertIs(det.observe(), P)
        self.assertEqual(calls, ["192.168.1.50"])

    def test_phone_missing_but_gateway_up_is_absent(self):
        det, _ = self.make({"192.168.0.1"})
        self.assertIs(det.observe(), A)

    def test_phone_and_gateway_missing_is_unknown(self):
        det, _ = self.make(set())
        self.assertIs(det.observe(), U)

    def test_no_gateway_is_unknown_not_absent(self):
        det, _ = self.make(set(), gateway=None)
        self.assertIs(det.observe(), U)

    def test_explicit_check_host_overrides_gateway(self):
        det, calls = self.make({"10.0.0.1"}, gateway="192.168.0.1", check_host="10.0.0.1")
        self.assertIs(det.observe(), A)
        self.assertNotIn("192.168.0.1", calls)

    def test_retries_before_giving_up_on_phone(self):
        results = iter([False, False, True])
        det = PingDetector("192.168.1.50", attempts=3, ping_fn=lambda h, t: next(results))
        self.assertTrue(det.phone_reachable())


if __name__ == "__main__":
    unittest.main()
