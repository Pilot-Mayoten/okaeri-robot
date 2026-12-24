import ipaddress
import json
import tempfile
import unittest
from pathlib import Path

from okaeri.app import Monitor
from okaeri.config import Config
from okaeri.detector import Observation as O
from okaeri.phone_ip import PhoneIpKeeper, load_phone_mac
from okaeri.rediscovery import PhoneRediscoverer, normalize_mac, parse_neigh
from okaeri.tracker import Tracker

P, A = O.PRESENT, O.ABSENT
MAC = "aa:bb:cc:dd:ee:ff"
IFACES = [ipaddress.IPv4Interface("192.168.1.10/24")]
GATEWAY = "192.168.1.1"


def make_rediscoverer(neigh_rows, reachable, mdns_sources=(), sweep_sources=(), mac=MAC):
    calls = {"mdns": 0, "sweep": 0}
    state = {"rows": list(neigh_rows)}

    def mdns(interfaces):
        calls["mdns"] += 1
        return set(mdns_sources)

    def sweep(interfaces):
        calls["sweep"] += 1
        # 走査で ARP テーブルが温まる様子をまねる
        state["rows"] = list(sweep_sources)
        return set()

    red = PhoneRediscoverer(
        mac=mac,
        interfaces_fn=lambda: IFACES,
        gateway_fn=lambda: GATEWAY,
        neigh_fn=lambda: list(state["rows"]),
        mdns_fn=mdns,
        sweep_fn=sweep,
        ping_fn=lambda host, timeout: host in reachable,
    )
    return red, calls


class ParseNeighTest(unittest.TestCase):
    def test_parses_rows_and_drops_failed(self):
        text = (
            "192.168.1.50 dev wlan0 lladdr AA:BB:CC:DD:EE:FF REACHABLE\n"
            "192.168.1.51 dev wlan0 FAILED\n"
            "192.168.1.52 dev wlan0 lladdr 11:22:33:44:55:66 STALE\n"
        )
        self.assertEqual(
            parse_neigh(text),
            [("192.168.1.50", MAC, "REACHABLE"), ("192.168.1.52", "11:22:33:44:55:66", "STALE")],
        )

    def test_normalize_mac(self):
        self.assertEqual(normalize_mac("AA-BB-CC-DD-EE-FF"), MAC)
        self.assertIsNone(normalize_mac("not a mac"))
        self.assertIsNone(normalize_mac(None))


class FindTest(unittest.TestCase):
    def test_finds_via_neigh_table(self):
        red, calls = make_rediscoverer([("192.168.1.60", MAC, "REACHABLE")], {"192.168.1.60"})
        self.assertEqual(red.find(), "192.168.1.60")
        self.assertEqual(calls, {"mdns": 0, "sweep": 0})

    def test_stale_old_ip_is_not_adopted_and_sweep_finds_new(self):
        # 古い IP の ARP 行が残っていても ping が通らなければ採用せず、走査で新しい IP を見つける
        red, calls = make_rediscoverer(
            [("192.168.1.50", MAC, "STALE")],
            {"192.168.1.60"},
            sweep_sources=[("192.168.1.50", MAC, "STALE"), ("192.168.1.60", MAC, "REACHABLE")],
        )
        self.assertEqual(red.find(sweep=True), "192.168.1.60")
        self.assertEqual(calls["sweep"], 1)

    def test_mdns_response_matched_by_mac(self):
        rows = [("192.168.1.60", MAC, "STALE")]
        # 最初の neigh 照合では ping が通らないが、mDNS 応答後は通るようになる
        reachable = set()
        red, calls = make_rediscoverer(rows, reachable, mdns_sources={"192.168.1.60"})
        orig_mdns = red._mdns

        def mdns(interfaces):
            reachable.add("192.168.1.60")
            return orig_mdns(interfaces)

        red._mdns = mdns
        self.assertEqual(red.find(sweep=False), "192.168.1.60")
        self.assertEqual(calls["sweep"], 0)

    def test_no_mac_no_search(self):
        red, calls = make_rediscoverer([("192.168.1.60", MAC, "REACHABLE")],
                                       {"192.168.1.60"}, mac=None)
        self.assertIsNone(red.find())
        self.assertEqual(calls, {"mdns": 0, "sweep": 0})

    def test_gateway_and_outside_lan_are_rejected(self):
        red, _ = make_rediscoverer(
            [(GATEWAY, MAC, "REACHABLE"), ("10.0.0.5", MAC, "REACHABLE")],
            {GATEWAY, "10.0.0.5"},
        )
        self.assertIsNone(red.find(sweep=False))

    def test_learn_mac(self):
        red, _ = make_rediscoverer([("192.168.1.50", MAC, "REACHABLE")], set(), mac=None)
        self.assertEqual(red.learn_mac("192.168.1.50"), MAC)
        self.assertEqual(red.mac, MAC)


class KeeperMacTest(unittest.TestCase):
    def test_mac_is_saved_and_loaded(self):
        with tempfile.TemporaryDirectory() as d:
            state = str(Path(d) / "phone_ip.state")

            class Det:
                phone_ip = "192.168.1.50"

            keeper = PhoneIpKeeper(Det(), "192.168.1.50", state,
                                   interfaces_fn=lambda: IFACES, gateway_fn=lambda: GATEWAY)
            keeper.learn_mac(MAC)
            data = json.loads(Path(state).read_text())
            self.assertEqual(data["phone_mac"], MAC)
            cfg = Config(phone_ip="192.168.1.50", phone_ip_state_file=state)
            self.assertEqual(load_phone_mac(cfg), MAC)
            # config の phone_ip を書き換えたら学習値は捨てる (従来の規則)
            cfg2 = Config(phone_ip="192.168.1.99", phone_ip_state_file=state)
            self.assertIsNone(load_phone_mac(cfg2))
            # IP 更新後も MAC が残る
            self.assertEqual(keeper.offer("192.168.1.60"), "updated")
            self.assertEqual(json.loads(Path(state).read_text())["phone_mac"], MAC)


class FakeDetector:
    def __init__(self, seq):
        self.seq = list(seq)
        self.phone_ip = "192.168.1.50"

    def observe(self):
        return self.seq.pop(0)


class FakeRediscoverer:
    def __init__(self, found=None, mac=MAC):
        self.found = found
        self.mac = mac
        self.find_calls = []

    def learn_mac(self, ip):
        return self.mac

    def find(self, sweep=True):
        self.find_calls.append(sweep)
        return self.found


def make_monitor(seq, rediscoverer, **cfg_kw):
    cfg = Config(phone_ip="192.168.1.50", startup_settle_sec=0, **cfg_kw)
    det = FakeDetector(seq)
    keeper = PhoneIpKeeper(det, "192.168.1.50", "",
                           interfaces_fn=lambda: IFACES, gateway_fn=lambda: GATEWAY)
    spoken = []
    mon = Monitor(cfg, det, Tracker(1800, 2), lambda: spoken.append(1),
                  ip_keeper=keeper, rediscoverer=rediscoverer)
    return mon, det, keeper, spoken


class MonitorRediscoveryTest(unittest.TestCase):
    def test_ip_change_while_home_is_fixed_before_away(self):
        # 在宅中に IP が変わり ping が届かなくなっても、探し直して HOME のまま
        red = FakeRediscoverer(found="192.168.1.60")
        mon, det, keeper, spoken = make_monitor([P] + [A] * 50, red)
        mon.step(0)  # PRESENT (HOME)
        for t in range(5, 200, 5):
            mon.step(t)
        self.assertEqual(det.phone_ip, "192.168.1.60")
        self.assertEqual(mon.tracker.state.value, "HOME")
        self.assertEqual(spoken, [])
        self.assertEqual(keeper.phone_mac, MAC)

    def test_scan_waits_for_after_sec_and_interval(self):
        red = FakeRediscoverer(found=None)
        mon, _det, _keeper, _spoken = make_monitor([P] + [A] * 100, red)
        mon.step(0)
        for t in range(5, 120, 5):
            mon.step(t)
        self.assertEqual(red.find_calls, [])  # 120秒未満は探さない
        mon.step(125)  # ABSENT 開始 (t=5) から120秒
        self.assertEqual(len(red.find_calls), 1)
        mon.step(200)
        self.assertEqual(len(red.find_calls), 1)  # 間隔180秒未満は繰り返さない
        mon.step(310)
        self.assertEqual(len(red.find_calls), 2)

    def test_rejected_arrival_ip_triggers_immediate_scan(self):
        # 帰宅通知の IP が却下されたら、次の周期ですぐ探し直す
        red = FakeRediscoverer(found="192.168.1.60")
        mon, det, _keeper, spoken = make_monitor([A, A, P], red)
        mon.step(0)  # 初期 AWAY
        status, _reason, ip_status = mon.phone_arrived("100.64.0.1")  # 私設でない値
        self.assertEqual((status, ip_status), ("greeted", "rejected"))
        mon.step(5)
        self.assertEqual(det.phone_ip, "192.168.1.60")
        self.assertEqual(mon.tracker.state.value, "HOME")

    def test_away_sweep_is_throttled(self):
        red = FakeRediscoverer(found=None)
        mon, _det, _keeper, _spoken = make_monitor([A] * 100, red)
        mon.step(0)  # 初期 AWAY
        mon.step(200)  # 最初の探し直しは走査あり
        mon.step(400)  # AWAY 中は走査なし (mDNS まで)
        mon.step(1200)  # 900秒たてば走査あり
        self.assertEqual(red.find_calls, [True, False, True])

    def test_rediscovery_exception_does_not_stop_monitor(self):
        class Boom(FakeRediscoverer):
            def find(self, sweep=True):
                raise RuntimeError("boom")

        mon, _det, _keeper, _spoken = make_monitor([P, A, A], Boom())
        mon.step(0)
        mon.step(5)
        mon.step(200)  # 例外が出ても step は返る
        self.assertEqual(mon.tracker.state.value, "HOME")


if __name__ == "__main__":
    unittest.main()
