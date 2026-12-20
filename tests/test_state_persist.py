"""在宅/不在の状態を、再起動をまたいで引き継ぐ機能のテスト。"""

import json
import tempfile
import threading
import unittest
from pathlib import Path

from okaeri.app import Monitor
from okaeri.config import Config, load_config
from okaeri.detector import Observation as O
from okaeri.statefile import load_state, save_state
from okaeri.tracker import State, Tracker

P, A, U = O.PRESENT, O.ABSENT, O.UNKNOWN


class FakeDetector:
    def __init__(self, seq):
        self.seq = list(seq)
        self.phone_ip = "192.168.1.50"

    def observe(self):
        return self.seq.pop(0)


class Env:
    def __init__(self, tmp, seq, saved=None, settle=60, use_file=True):
        self.path = str(Path(tmp) / "okaeri.state") if use_file else ""
        if saved is not None:
            Path(self.path).write_text(json.dumps({"state": saved}), encoding="utf-8")
        self.spoken, self.done = [], threading.Event()
        cfg = Config(phone_ip="192.168.1.50", startup_settle_sec=settle, home_state_file=self.path)
        self.mon = Monitor(cfg, FakeDetector(seq), Tracker(600, 2),
                           lambda: (self.spoken.append(1), self.done.set()))

    def drive(self, n, step=20):
        return [self.mon.step(i * step) for i in range(n)]

    def saved(self):
        return load_state(self.path)


class StateFileTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = str(Path(self._tmp.name) / "okaeri.state")

    def test_roundtrip(self):
        for s in (State.HOME, State.AWAY):
            save_state(self.path, s)
            self.assertIs(load_state(self.path), s)

    def test_missing_file_and_empty_path(self):
        self.assertIsNone(load_state(self.path))
        self.assertIsNone(load_state(""))
        save_state("", State.HOME)  # 例外にならない・何も作らない
        self.assertEqual(list(Path(self._tmp.name).iterdir()), [])

    def test_broken_content_is_not_restored(self):
        for content in ("not json", "[]", "null", "{}", '{"state": "SLEEPING"}', '{"state": 1}', '{"state": null}'):
            Path(self.path).write_text(content, encoding="utf-8")
            with self.assertLogs("okaeri", level="WARNING"):
                self.assertIsNone(load_state(self.path), content)

    def test_save_failure_does_not_raise(self):
        with self.assertLogs("okaeri", level="WARNING"):
            save_state("/nonexistent-dir/okaeri.state", State.HOME)


class RestartScenarioTest(unittest.TestCase):
    """2026-12-20 22:26 に実機で起きたこと: 再起動の直後、眠った iPhone が最初は応答しない。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def env(self, seq, **kw):
        return Env(self._tmp.name, seq, **kw)

    def test_restart_at_home_with_sleeping_phone_stays_silent(self):
        # 前回は HOME。再起動後、100秒間 (保留の60秒より長く) 見えず、そのあと応答する
        e = self.env([A] * 5 + [P, P, P], saved="HOME")
        e.drive(8)
        self.assertEqual(e.spoken, [])
        self.assertIs(e.mon.tracker.state, State.HOME)

    def test_without_saved_state_the_old_weakness_is_still_there(self):
        # 保存が無いとき (初めての起動・ファイルを消したとき) は、従来どおり。これが、直した問題の再現
        e = self.env([A] * 5 + [P, P, P])
        e.drive(8)
        self.assertEqual(e.spoken, [1])

    def test_restart_while_away_then_return_speaks_once(self):
        e = self.env([A, A, P, P, P], saved="AWAY")
        e.drive(5)
        self.assertEqual(e.spoken, [1])
        self.assertIs(e.mon.tracker.state, State.HOME)
        self.assertIs(e.saved(), State.HOME)

    def test_restored_home_goes_away_only_after_the_threshold(self):
        e = self.env([A] * 40, saved="HOME")
        e.drive(40, step=20)  # 20秒 x 40 = 800秒 > 600秒
        self.assertIs(e.mon.tracker.state, State.AWAY)
        self.assertEqual(e.spoken, [])

    def test_restored_state_skips_startup_settle(self):
        e = self.env([A, A], saved="HOME", settle=60)
        e.drive(2, step=5)
        self.assertIs(e.mon.tracker.state, State.HOME)  # 保留せず、最初から HOME

    def test_network_down_at_boot_does_not_lose_restored_state(self):
        e = self.env([U, U, P], saved="HOME")
        e.drive(3)
        self.assertIs(e.mon.tracker.state, State.HOME)
        self.assertEqual(e.spoken, [])

    def test_phone_notice_works_right_after_boot_when_restored_away(self):
        e = self.env([], saved="AWAY")
        self.assertEqual(e.mon.phone_arrived(), ("greeted", "arrived", "none"))
        self.assertTrue(e.done.wait(2))
        self.assertIs(e.saved(), State.HOME)

    def test_phone_notice_right_after_boot_when_restored_home_is_silent(self):
        e = self.env([], saved="HOME")
        self.assertEqual(e.mon.phone_arrived(), ("ignored", "already_home", "none"))
        self.assertEqual(e.spoken, [])


class PersistTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def test_each_transition_is_saved(self):
        e = Env(self._tmp.name, [P] + [A] * 40 + [P, P])
        e.mon.step(0)
        self.assertIs(e.saved(), State.HOME)  # INITIAL_HOME
        for i in range(1, 41):
            e.mon.step(i * 20)
        self.assertIs(e.saved(), State.AWAY)  # WENT_AWAY
        e.mon.step(41 * 20)
        e.mon.step(42 * 20)
        self.assertIs(e.saved(), State.HOME)  # ARRIVED
        self.assertEqual(e.spoken, [1])

    def test_initial_away_is_saved(self):
        e = Env(self._tmp.name, [A] * 5, settle=60)
        e.drive(5)
        self.assertIs(e.saved(), State.AWAY)

    def test_unchanged_state_does_not_rewrite_the_file(self):
        e = Env(self._tmp.name, [P] * 5)
        e.drive(1)
        first = Path(e.path).stat().st_mtime_ns
        e.drive(4)
        self.assertEqual(Path(e.path).stat().st_mtime_ns, first)

    def test_empty_state_file_setting_keeps_old_behavior(self):
        e = Env(self._tmp.name, [P] * 3, use_file=False)
        e.drive(3)
        self.assertEqual(list(Path(self._tmp.name).iterdir()), [])
        self.assertIs(e.mon.tracker.state, State.HOME)

    def test_unwritable_state_file_does_not_stop_monitoring(self):
        cfg = Config(phone_ip="192.168.1.50", startup_settle_sec=0, home_state_file="/nonexistent-dir/okaeri.state")
        mon = Monitor(cfg, FakeDetector([P, A]), Tracker(600, 2), lambda: None)
        with self.assertLogs("okaeri", level="WARNING"):
            mon.step(0)
        mon.step(20)
        self.assertIs(mon.tracker.state, State.HOME)


class ConfigTest(unittest.TestCase):
    def test_default_path_next_to_config_and_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            c = Path(d) / "config.toml"
            c.write_text('phone_ip = "192.168.1.50"\n', encoding="utf-8")
            self.assertEqual(load_config(c).home_state_file, str(Path(d).resolve() / "okaeri.state"))
            c.write_text('phone_ip = "192.168.1.50"\nhome_state_file = ""\n', encoding="utf-8")
            self.assertEqual(load_config(c).home_state_file, "")


if __name__ == "__main__":
    unittest.main()
