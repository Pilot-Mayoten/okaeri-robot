"""受け入れテスト (SPEC 8章) の状態遷移部分を、偽の時計で再現する。"""

import unittest

from okaeri.detector import Detector, Kind, Obs, State

P, A, U = Obs.PRESENT, Obs.ABSENT, Obs.UNKNOWN
POLL = 20


def make(grace=0.0, away=600.0, confirm=2):
    return Detector(away_threshold_sec=away, arrive_confirm_count=confirm,
                    startup_grace_sec=grace, max_gap_sec=POLL * 3 + 60)


class Driver:
    """一定間隔で観測を流し込み、発生したイベント種別を記録する。"""

    def __init__(self, det):
        self.det = det
        self.t = 0.0
        self.kinds = []

    def run(self, obs, seconds):
        steps = int(seconds / POLL)
        for _ in range(steps):
            self.kinds += [e.kind for e in self.det.feed(obs, self.t)]
            self.t += POLL
        return self

    def count(self, kind):
        return self.kinds.count(kind)


class Acceptance(unittest.TestCase):
    def test_home_for_one_hour_never_arrives(self):  # 受け入れ1
        d = Driver(make()).run(P, 3600)
        self.assertEqual(d.kinds, [Kind.INIT_HOME])
        self.assertEqual(d.det.state, State.HOME)

    def test_long_absence_then_return_arrives_exactly_once(self):  # 受け入れ2
        d = Driver(make()).run(P, 60).run(A, 700).run(P, 3600)
        self.assertEqual(d.count(Kind.WENT_AWAY), 1)
        self.assertEqual(d.count(Kind.ARRIVED), 1)
        self.assertEqual(d.kinds.index(Kind.WENT_AWAY) < d.kinds.index(Kind.ARRIVED), True)

    def test_departure_itself_is_silent(self):
        d = Driver(make()).run(P, 60).run(A, 3600)
        self.assertEqual(d.count(Kind.ARRIVED), 0)

    def test_short_absence_is_silent(self):  # 受け入れ3 (10分ルール)
        d = Driver(make()).run(P, 60).run(A, 580).run(P, 600)
        self.assertEqual(d.count(Kind.WENT_AWAY), 0)
        self.assertEqual(d.count(Kind.ARRIVED), 0)

    def test_absence_exactly_at_threshold_becomes_away(self):
        d = Driver(make()).run(P, 60).run(A, 620)
        self.assertEqual(d.det.state, State.AWAY)

    def test_second_absence_can_greet_again_but_not_without_away(self):
        d = Driver(make()).run(P, 60).run(A, 700).run(P, 600)
        self.assertEqual(d.count(Kind.ARRIVED), 1)
        d.run(A, 300).run(P, 600)  # 10分未満の外出 -> 喋らない
        self.assertEqual(d.count(Kind.ARRIVED), 1)
        d.run(A, 700).run(P, 600)  # 10分以上 -> もう1回
        self.assertEqual(d.count(Kind.ARRIVED), 2)

    def test_restart_while_home_is_silent(self):  # 受け入れ4 (新しい Detector = プロセス再起動)
        d = Driver(make()).run(P, 3600)
        d2 = Driver(make()).run(P, 3600)
        self.assertEqual(d2.kinds, [Kind.INIT_HOME])

    def test_restart_while_away_then_return_greets_once(self):
        d = Driver(make(grace=0)).run(A, 300).run(P, 300)
        self.assertEqual(d.kinds, [Kind.INIT_AWAY, Kind.ARRIVED])

    def test_router_reboot_while_home_is_silent(self):  # 受け入れ5
        # 停電から復旧してルーターが再起動、iPhone が戻るまでしばらく ABSENT
        d = Driver(make()).run(P, 60).run(U, 300).run(A, 200).run(P, 600)
        self.assertEqual(d.kinds, [Kind.INIT_HOME])

    def test_long_outage_does_not_accumulate_absence(self):
        # 不在 9分 -> 断 30分 -> 不在 9分: 連続10分に満たないので AWAY にならない
        d = Driver(make()).run(P, 60).run(A, 540).run(U, 1800).run(A, 540).run(P, 600)
        self.assertEqual(d.kinds, [Kind.INIT_HOME])

    def test_outage_then_phone_visible_never_greets_from_home(self):
        d = Driver(make()).run(P, 60).run(U, 3600).run(P, 600)
        self.assertEqual(d.count(Kind.ARRIVED), 0)


class Startup(unittest.TestCase):
    def test_boot_with_network_down_waits_silently(self):
        d = Driver(make(grace=120)).run(U, 3600)
        self.assertEqual(d.kinds, [])
        self.assertEqual(d.det.state, State.STARTING)

    def test_boot_after_power_outage_phone_rejoins_within_grace(self):
        # Pi と ルーター同時復旧。ネットワークは先に上がり、iPhone が遅れて戻る
        d = Driver(make(grace=120)).run(U, 100).run(A, 80).run(P, 600)
        self.assertEqual(d.kinds, [Kind.INIT_HOME])  # 喋らない

    def test_boot_literal_spec_grace_zero_would_greet(self):
        # grace=0 (仕様の字面どおり) だと上のケースで在宅中に喋る。grace を設ける理由の記録。
        d = Driver(make(grace=0)).run(U, 100).run(A, 80).run(P, 600)
        self.assertEqual(d.kinds, [Kind.INIT_AWAY, Kind.ARRIVED])

    def test_boot_phone_never_seen_becomes_away_after_grace(self):
        d = Driver(make(grace=120)).run(A, 300)
        self.assertEqual(d.kinds, [Kind.INIT_AWAY])

    def test_outage_during_grace_restarts_grace(self):
        d = Driver(make(grace=120)).run(A, 100).run(U, 20).run(A, 100)
        self.assertEqual(d.det.state, State.STARTING)


class Continuity(unittest.TestCase):
    def test_arrival_needs_consecutive_sightings(self):
        det = make(confirm=2)
        d = Driver(det).run(P, 60).run(A, 700)
        self.assertEqual(det.state, State.AWAY)
        d.run(P, POLL).run(A, POLL).run(P, POLL).run(A, POLL)  # 交互 -> 確定しない
        self.assertEqual(d.count(Kind.ARRIVED), 0)
        d.run(P, POLL * 2)
        self.assertEqual(d.count(Kind.ARRIVED), 1)

    def test_unknown_between_sightings_breaks_streak(self):
        det = make(confirm=2)
        d = Driver(det).run(P, 60).run(A, 700).run(P, POLL).run(U, POLL).run(P, POLL)
        self.assertEqual(d.count(Kind.ARRIVED), 0)

    def test_time_gap_resets_absence(self):
        det = make()
        det.feed(P, 0)
        det.feed(A, 20)
        # プロセス停止などで 1時間 観測が空いた後の ABSENT は「連続不在」に数えない
        ev = det.feed(A, 20 + 3600)
        self.assertIn(Kind.GAP, [e.kind for e in ev])
        self.assertEqual(det.state, State.HOME)

    def test_time_gap_resets_arrival_streak(self):
        det = make(confirm=2)
        Driver(det).run(P, 20).run(A, 700)
        t = 2000.0
        det.feed(P, t)
        ev = det.feed(P, t + 3600)
        self.assertNotIn(Kind.ARRIVED, [e.kind for e in ev])

    def test_confirm_count_one(self):
        d = Driver(make(confirm=1)).run(P, 60).run(A, 700).run(P, POLL)
        self.assertEqual(d.count(Kind.ARRIVED), 1)


if __name__ == "__main__":
    unittest.main()
