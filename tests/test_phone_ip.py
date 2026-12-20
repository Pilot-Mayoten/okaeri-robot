"""iPhone の IP を、通知で自動で直す機能のテスト。"""

import http.client
import ipaddress
import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path

from okaeri.app import Monitor
from okaeri.config import Config
from okaeri.detector import Observation as O
from okaeri.phone_ip import PhoneIpKeeper, check_candidate, resolve_phone_ip
from okaeri.receiver import BriefServer, extract_phone_ip, make_handler
from okaeri.tracker import State, Tracker

ARRIVE = "a" * 40
# Pi が 192.168.150.5/23 (150.0〜151.255) の LAN にいて、ルーターが 192.168.150.1 という想定
LAN = [ipaddress.IPv4Interface("192.168.150.5/23")]
GW = "192.168.150.1"


class CheckCandidateTest(unittest.TestCase):
    def check(self, raw):
        return check_candidate(raw, LAN, GW)

    def test_accepts_host_in_lan_including_the_other_half_of_a_slash23(self):
        self.assertEqual(self.check("192.168.151.4"), ("192.168.151.4", "ok"))
        self.assertEqual(self.check(" 192.168.150.77 "), ("192.168.150.77", "ok"))

    def test_rejects_non_ipv4(self):
        for bad in ("fe80::1", "hello", "", "192.168.151", "192.168.151.4/23", "192.168.151.256"):
            self.assertIsNone(self.check(bad)[0], bad)
        for bad in (None, 5, ["192.168.151.4"], {"a": 1}):
            self.assertEqual(self.check(bad), (None, "not_a_string"))

    def test_rejects_non_private_and_special(self):
        for bad, why in (("8.8.8.8", "not_private"), ("127.0.0.1", "not_private"),
                         ("169.254.1.1", "not_private"), ("224.0.0.1", "not_private"),
                         ("0.0.0.0", "not_private"), ("0.0.0.5", "not_private"), ("100.64.0.5", "not_private")):
            self.assertEqual(self.check(bad), (None, why), bad)

    def test_rejects_private_but_outside_the_lan(self):
        self.assertEqual(self.check("192.168.152.4"), (None, "outside_lan"))
        self.assertEqual(self.check("10.0.0.7"), (None, "outside_lan"))

    def test_rejects_network_broadcast_pi_and_gateway(self):
        self.assertEqual(self.check("192.168.150.0"), (None, "not_a_host"))
        self.assertEqual(self.check("192.168.151.255"), (None, "not_a_host"))
        self.assertEqual(self.check("192.168.150.5"), (None, "pi_itself"))
        self.assertEqual(self.check("192.168.150.1"), (None, "gateway"))

    def test_unknown_lan_means_no_update(self):
        self.assertEqual(check_candidate("192.168.151.4", [], GW), (None, "lan_unknown"))


class FakeDetector:
    def __init__(self, ip):
        self.phone_ip = ip


class KeeperTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = str(Path(self._tmp.name) / "phone_ip.state")
        self.det = FakeDetector("192.168.150.20")
        self.keeper = PhoneIpKeeper(self.det, "192.168.150.20", self.state,
                                    interfaces_fn=lambda: LAN, gateway_fn=lambda: GW)

    def test_update_changes_detector_and_persists(self):
        self.assertEqual(self.keeper.offer("192.168.151.4"), "updated")
        self.assertEqual(self.det.phone_ip, "192.168.151.4")
        data = json.loads(Path(self.state).read_text(encoding="utf-8"))
        self.assertEqual((data["phone_ip"], data["config_phone_ip"]), ("192.168.151.4", "192.168.150.20"))

    def test_same_ip_is_unchanged_and_writes_nothing(self):
        self.assertEqual(self.keeper.offer("192.168.150.20"), "unchanged")
        self.assertFalse(Path(self.state).exists())

    def test_missing_value_is_none(self):
        for v in (None, "", "  "):
            self.assertEqual(self.keeper.offer(v), "none")
        self.assertEqual(self.det.phone_ip, "192.168.150.20")

    def test_bad_value_is_rejected_and_keeps_old_ip(self):
        with self.assertLogs("okaeri", level="WARNING"):
            self.assertEqual(self.keeper.offer("8.8.8.8"), "rejected")
        self.assertEqual(self.det.phone_ip, "192.168.150.20")
        self.assertFalse(Path(self.state).exists())

    def test_save_failure_keeps_in_memory_update(self):
        keeper = PhoneIpKeeper(self.det, "192.168.150.20", "/nonexistent-dir/phone_ip.state",
                               interfaces_fn=lambda: LAN, gateway_fn=lambda: GW)
        with self.assertLogs("okaeri", level="WARNING"):
            self.assertEqual(keeper.offer("192.168.151.4"), "updated")
        self.assertEqual(self.det.phone_ip, "192.168.151.4")

    def test_empty_state_file_setting_means_memory_only(self):
        keeper = PhoneIpKeeper(self.det, "192.168.150.20", "", interfaces_fn=lambda: LAN, gateway_fn=lambda: GW)
        self.assertEqual(keeper.offer("192.168.151.4"), "updated")
        self.assertEqual(list(Path(self._tmp.name).iterdir()), [])


class ResolveTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name) / "phone_ip.state"

    def cfg(self, ip="192.168.150.20", state=True):
        return Config(phone_ip=ip, phone_ip_state_file=str(self.state) if state else "")

    def write(self, **data):
        self.state.write_text(json.dumps(data), encoding="utf-8")

    def test_no_file_uses_config(self):
        self.assertEqual(resolve_phone_ip(self.cfg()), ("192.168.150.20", "config"))

    def test_learned_value_is_used_while_config_is_untouched(self):
        self.write(phone_ip="192.168.151.4", config_phone_ip="192.168.150.20")
        self.assertEqual(resolve_phone_ip(self.cfg()), ("192.168.151.4", "learned"))

    def test_editing_config_phone_ip_wins_over_learned(self):
        self.write(phone_ip="192.168.151.4", config_phone_ip="192.168.150.20")
        self.assertEqual(resolve_phone_ip(self.cfg(ip="192.168.151.99")), ("192.168.151.99", "config"))

    def test_disabled_state_file_ignores_it(self):
        self.write(phone_ip="192.168.151.4", config_phone_ip="192.168.150.20")
        self.assertEqual(resolve_phone_ip(self.cfg(state=False)), ("192.168.150.20", "config"))

    def test_broken_or_unsafe_state_falls_back_to_config(self):
        for content in ("not json", "[]", "null",
                        json.dumps({"phone_ip": "8.8.8.8", "config_phone_ip": "192.168.150.20"}),
                        json.dumps({"phone_ip": "x", "config_phone_ip": "192.168.150.20"}),
                        json.dumps({"phone_ip": 5, "config_phone_ip": "192.168.150.20"}),
                        json.dumps({"phone_ip": "0.0.0.5", "config_phone_ip": "192.168.150.20"})):
            self.state.write_text(content, encoding="utf-8")
            self.assertEqual(resolve_phone_ip(self.cfg()), ("192.168.150.20", "config"), content)


class ExtractTest(unittest.TestCase):
    def test_forms(self):
        self.assertIsNone(extract_phone_ip(b""))
        self.assertIsNone(extract_phone_ip(b"   \n"))
        self.assertEqual(extract_phone_ip(b'{"phone_ip": "192.168.151.4"}'), "192.168.151.4")
        self.assertEqual(extract_phone_ip(b'"192.168.151.4"'), "192.168.151.4")
        self.assertEqual(extract_phone_ip(b"192.168.151.4\n"), "192.168.151.4")
        self.assertIsNone(extract_phone_ip(b'{"other": 1}'))
        self.assertIsNone(extract_phone_ip(b"[1, 2]"))
        self.assertIsNone(extract_phone_ip(b"123"))  # 数値の JSON は、文字列ではないので使わない
        self.assertEqual(extract_phone_ip(b"\xff\xfe garbage"), "\ufffd\ufffd garbage")  # 例外にしない


class FakeDetectorSeq:
    def __init__(self, seq, ip="192.168.150.20"):
        self.seq = list(seq)
        self.phone_ip = ip

    def observe(self):
        return self.seq.pop(0)


class MonitorIpTest(unittest.TestCase):
    def make(self, seq):
        det = FakeDetectorSeq(seq)
        keeper = PhoneIpKeeper(det, "192.168.150.20", "", interfaces_fn=lambda: LAN, gateway_fn=lambda: GW)
        spoken, done = [], threading.Event()
        mon = Monitor(Config(phone_ip="192.168.150.20", startup_settle_sec=0), det, Tracker(600, 2),
                      lambda: (spoken.append(1), done.set()), ip_keeper=keeper)
        return mon, det, spoken, done

    def test_away_arrival_with_new_ip_speaks_once_and_fixes_ip(self):
        mon, det, spoken, done = self.make([O.ABSENT])
        mon.step(0)
        self.assertEqual(mon.phone_arrived("192.168.151.4"), ("greeted", "arrived", "updated"))
        self.assertTrue(done.wait(2))
        self.assertEqual(det.phone_ip, "192.168.151.4")
        self.assertEqual(spoken, [1])

    def test_ip_is_fixed_even_when_already_home_and_stays_silent(self):
        mon, det, spoken, done = self.make([O.PRESENT])
        mon.step(0)
        self.assertEqual(mon.phone_arrived("192.168.151.4"), ("ignored", "already_home", "updated"))
        self.assertEqual(det.phone_ip, "192.168.151.4")
        self.assertFalse(done.wait(0.2))
        self.assertEqual(spoken, [])

    def test_ip_is_fixed_even_before_state_is_decided(self):
        mon, det, spoken, done = self.make([])
        self.assertEqual(mon.phone_arrived("192.168.151.4"), ("ignored", "not_ready", "updated"))
        self.assertEqual(det.phone_ip, "192.168.151.4")

    def test_bad_ip_does_not_stop_the_greeting(self):
        mon, det, spoken, done = self.make([O.ABSENT])
        mon.step(0)
        with self.assertLogs("okaeri", level="WARNING"):
            self.assertEqual(mon.phone_arrived("8.8.8.8"), ("greeted", "arrived", "rejected"))
        self.assertTrue(done.wait(2))
        self.assertEqual(det.phone_ip, "192.168.150.20")

    def test_crash_in_keeper_does_not_stop_the_greeting(self):
        mon, det, spoken, done = self.make([O.ABSENT])
        mon.step(0)

        def boom(raw):
            raise RuntimeError("disk exploded")

        mon.ip_keeper.offer = boom
        with self.assertLogs("okaeri", level="ERROR"):
            self.assertEqual(mon.phone_arrived("192.168.151.4"), ("greeted", "arrived", "error"))
        self.assertTrue(done.wait(2))

    def test_learned_ip_makes_ping_see_the_phone_again(self):
        # 学習のあとは、新しい IP への ping が通るので、在宅のまま不在と思い込まない
        mon, det, spoken, done = self.make([O.ABSENT, O.PRESENT, O.PRESENT])
        mon.step(0)
        mon.phone_arrived("192.168.151.4")
        self.assertTrue(done.wait(2))
        mon.step(10)
        mon.step(20)
        self.assertIs(mon.tracker.state, State.HOME)
        self.assertEqual(spoken, [1])  # ping 側の帰宅で、二重に喋らない


class HttpIpTest(unittest.TestCase):
    def setUp(self):
        self.offered = []

        def on_arrived(phone_ip):
            self.offered.append(phone_ip)
            return "ignored", "already_home", "updated"

        handler = make_handler(None, "", 1000, arrive_token=ARRIVE, on_phone_arrived=on_arrived)
        self.server = BriefServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            c.request("POST", "/okaeri/v1/arrived", body=body, headers={"Authorization": f"Bearer {ARRIVE}"})
            r = c.getresponse()
            return r.status, json.loads(r.read())
        finally:
            c.close()

    def test_json_body_reaches_the_callback_and_status_is_returned(self):
        status, body = self.post(b'{"phone_ip": "192.168.151.4"}')
        self.assertEqual(status, 200)
        self.assertEqual(self.offered, ["192.168.151.4"])
        self.assertEqual(body["phone_ip"], "updated")
        self.assertNotIn("192.168.151.4", json.dumps(body))  # IP そのものは返さない

    def test_empty_body_offers_none(self):
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.offered, [None])

    def test_garbage_body_still_200(self):
        self.assertEqual(self.post(b"\xff\x00 not json")[0], 200)
        self.assertEqual(len(self.offered), 1)


class ConfigTest(unittest.TestCase):
    def test_load_config_fills_state_file_next_to_config(self):
        from okaeri.config import load_config

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "config.toml").write_text('phone_ip = "192.168.1.50"\n', encoding="utf-8")
            cfg = load_config(Path(d) / "config.toml")
            self.assertEqual(cfg.phone_ip_state_file, str(Path(d).resolve() / "phone_ip.state"))
            (Path(d) / "config.toml").write_text('phone_ip = "192.168.1.50"\nphone_ip_state_file = ""\n', encoding="utf-8")
            self.assertEqual(load_config(Path(d) / "config.toml").phone_ip_state_file, "")


if __name__ == "__main__":
    unittest.main()
