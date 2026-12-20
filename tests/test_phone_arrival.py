"""iPhone からの帰宅通知 (ping が iPhone を見失っても帰宅を拾う入口) のテスト。"""

import http.client
import json
import threading
import time
import unittest
from dataclasses import replace

from okaeri.app import Monitor
from okaeri.config import Config, ConfigError, _validate
from okaeri.detector import Observation as O
from okaeri.receiver import BriefServer, make_handler
from okaeri.tracker import Event, State, Tracker

P, A, U = O.PRESENT, O.ABSENT, O.UNKNOWN
ARRIVE = "a" * 40
BRIEF = "b" * 40


class TrackerPhoneTest(unittest.TestCase):
    def tracker(self):
        return Tracker(600, 2)

    def test_away_to_home_speaks_once(self):
        t = self.tracker()
        t.update(A, 0)  # INITIAL_AWAY
        self.assertEqual(t.arrive_from_phone(), Event.ARRIVED)
        self.assertIs(t.state, State.HOME)
        self.assertIsNone(t.arrive_from_phone())  # 2回目 (すでに在宅) は何もしない

    def test_home_is_ignored(self):
        t = self.tracker()
        t.update(P, 0)
        self.assertIsNone(t.arrive_from_phone())
        self.assertIs(t.state, State.HOME)

    def test_before_initial_state_is_ignored(self):
        t = self.tracker()
        self.assertIsNone(t.arrive_from_phone())
        self.assertIsNone(t.state)

    def test_after_phone_arrival_ping_arrival_does_not_speak_again(self):
        t = self.tracker()
        t.update(A, 0)
        t.arrive_from_phone()
        evs = [t.update(P, 20 + i) for i in range(5)]
        self.assertNotIn(Event.ARRIVED, evs)

    def test_phone_arrival_resets_absence_clock(self):
        t = self.tracker()
        t.update(P, 0)
        t.update(A, 10)  # 見えなくなった時刻を覚える
        t.state = State.AWAY  # (別の経路で AWAY になった想定)
        t.arrive_from_phone()
        # 帰宅の直後に、古い「見えない時間」で不在に戻ってはいけない
        self.assertIsNone(t.update(A, 11))
        self.assertIs(t.state, State.HOME)


class FakeDetector:
    def __init__(self, seq):
        self.seq = list(seq)

    def observe(self):
        return self.seq.pop(0)


def monitor(seq):
    spoken = []
    done = threading.Event()

    def speak():
        spoken.append(1)
        done.set()

    mon = Monitor(Config(phone_ip="192.168.1.50", startup_settle_sec=0), FakeDetector(seq), Tracker(600, 2), speak)
    return mon, spoken, done


class MonitorPhoneTest(unittest.TestCase):
    def test_away_then_phone_notice_speaks(self):
        mon, spoken, done = monitor([A])
        mon.step(0)  # INITIAL_AWAY
        self.assertEqual(mon.phone_arrived(), ("greeted", "arrived", "none"))
        self.assertTrue(done.wait(2))
        self.assertEqual(spoken, [1])
        self.assertEqual(mon.tracker.state, State.HOME)

    def test_home_phone_notice_is_silent(self):
        mon, spoken, done = monitor([P])
        mon.step(0)
        self.assertEqual(mon.phone_arrived(), ("ignored", "already_home", "none"))
        self.assertFalse(done.wait(0.2))
        self.assertEqual(spoken, [])

    def test_before_ready_is_silent(self):
        mon, spoken, done = monitor([])
        self.assertEqual(mon.phone_arrived(), ("ignored", "not_ready", "none"))
        self.assertEqual(spoken, [])

    def test_repeated_notice_speaks_only_once(self):
        mon, spoken, done = monitor([A])
        mon.step(0)
        first = mon.phone_arrived()
        second = mon.phone_arrived()
        self.assertEqual(first[0], "greeted")
        self.assertEqual(second, ("ignored", "already_home", "none"))
        self.assertTrue(done.wait(2))
        time.sleep(0.1)
        self.assertEqual(spoken, [1])

    def test_speech_failure_does_not_break_monitor(self):
        def boom():
            raise RuntimeError("no sound card")

        mon = Monitor(Config(phone_ip="192.168.1.50", startup_settle_sec=0), FakeDetector([A, P]), Tracker(600, 2), boom)
        mon.step(0)
        with self.assertLogs("okaeri", level="ERROR"):
            self.assertEqual(mon.phone_arrived()[0], "greeted")
            time.sleep(0.2)
        mon.step(20)  # 監視は続く


class HttpPhoneTest(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def on_arrived(phone_ip):
            self.calls.append(phone_ip)
            return "greeted", "arrived", "none"

        handler = make_handler(None, "", 1000, arrive_token=ARRIVE, on_phone_arrived=on_arrived)
        self.server = BriefServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            return r.status, json.loads(r.read())
        finally:
            c.close()

    def auth(self, token=ARRIVE):
        return {"Authorization": f"Bearer {token}"}

    def test_ok_with_empty_body(self):
        status, body = self.req("POST", "/okaeri/v1/arrived", headers=self.auth())
        self.assertEqual((status, body["status"]), (200, "greeted"))
        self.assertEqual(self.calls, [None])

    def test_ok_with_small_json_body_which_is_ignored(self):
        h = {**self.auth(), "Content-Type": "application/json"}
        status, _ = self.req("POST", "/okaeri/v1/arrived", body=b'{"x": 1}', headers=h)
        self.assertEqual(status, 200)

    def test_wrong_or_missing_token_is_401_and_never_speaks(self):
        for h in (self.auth("c" * 40), {}, {"Authorization": "Bearer "}, {"Authorization": "Basic " + ARRIVE}):
            status, _ = self.req("POST", "/okaeri/v1/arrived", headers=h)
            self.assertEqual(status, 401)
        self.assertEqual(self.calls, [])

    def test_brief_token_does_not_open_arrived(self):
        status, _ = self.req("POST", "/okaeri/v1/arrived", headers=self.auth(BRIEF))
        self.assertEqual(status, 401)

    def test_big_body_is_413(self):
        status, _ = self.req("POST", "/okaeri/v1/arrived", body=b"x" * 2000, headers=self.auth())
        self.assertEqual(status, 413)
        self.assertEqual(self.calls, [])

    def test_brief_routes_are_off_without_service(self):
        status, _ = self.req("POST", "/okaeri/v1/brief", body=b"x", headers=self.auth())
        self.assertEqual(status, 404)
        status, _ = self.req("GET", "/okaeri/v1/brief/2026-12-20", headers=self.auth())
        self.assertEqual(status, 404)

    def test_health_still_works(self):
        self.assertEqual(self.req("GET", "/okaeri/v1/health")[0], 200)

    def test_arrived_is_post_only(self):
        self.assertEqual(self.req("GET", "/okaeri/v1/arrived", headers=self.auth())[0], 404)


class DisabledTest(unittest.TestCase):
    def test_without_arrive_token_the_path_does_not_exist(self):
        handler = make_handler(None, "", 1000)  # arrive_token 空・通知先なし
        server = BriefServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        c.request("POST", "/okaeri/v1/arrived", headers={"Authorization": "Bearer "})
        self.assertEqual(c.getresponse().status, 404)
        c.close()


class ConfigTest(unittest.TestCase):
    base = Config(phone_ip="192.168.1.50")

    def test_default_is_disabled(self):
        self.assertEqual(self.base.arrive_token, "")
        _validate(self.base)

    def test_valid_token(self):
        _validate(replace(self.base, arrive_token=ARRIVE))

    def test_short_or_spaced_token_rejected_without_echoing_it(self):
        for bad in ("short", "x" * 31, "a" * 20 + " " + "b" * 20, " " + "a" * 40):
            with self.assertRaises(ConfigError) as cm:
                _validate(replace(self.base, arrive_token=bad))
            self.assertNotIn(bad.strip() or "x", str(cm.exception).replace("arrive_token", ""))

    def test_same_as_brief_token_rejected(self):
        with self.assertRaises(ConfigError):
            _validate(replace(self.base, arrive_token=ARRIVE, brief_token=ARRIVE, brief_enabled=True))

    def test_token_not_in_repr(self):
        self.assertNotIn(ARRIVE, repr(replace(self.base, arrive_token=ARRIVE)))


if __name__ == "__main__":
    unittest.main()
