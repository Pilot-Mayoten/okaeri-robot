import unittest

from okaeri.detector import Observation as O
from okaeri.tracker import Event, State, Tracker

P, A, U = O.PRESENT, O.ABSENT, O.UNKNOWN


def run(tracker, seq, start=0, step=20):
    """観測の列を step 秒ごとに流して、(時刻, イベント) の列を返す。"""
    out = []
    for i, obs in enumerate(seq):
        t = start + i * step
        ev = tracker.update(obs, t)
        if ev:
            out.append((t, ev))
    return out


def events(tracker, seq, **kw):
    return [e for _, e in run(tracker, seq, **kw)]


class TrackerTest(unittest.TestCase):
    def make(self):
        return Tracker(away_threshold_sec=600, confirm_count=2)

    def test_initial_home_is_silent(self):
        t = self.make()
        self.assertEqual(events(t, [P, P, P]), [Event.INITIAL_HOME])
        self.assertNotIn(Event.ARRIVED, events(t, [P] * 10))

    def test_initial_away_is_silent_until_arrival(self):
        t = self.make()
        self.assertEqual(events(t, [A, A]), [Event.INITIAL_AWAY])

    def test_leaving_does_not_speak(self):
        t = self.make()
        evs = events(t, [P] + [A] * 40)  # 20秒 x 40 = 800秒
        self.assertEqual(evs, [Event.INITIAL_HOME, Event.WENT_AWAY])
        self.assertNotIn(Event.ARRIVED, evs)

    def test_arrival_speaks_once_after_confirmation(self):
        t = self.make()
        evs = events(t, [P] + [A] * 40 + [P, P, P, P, P])
        self.assertEqual(evs.count(Event.ARRIVED), 1)
        self.assertEqual(evs[-1], Event.ARRIVED)

    def test_arrival_needs_consecutive_confirmations(self):
        t = self.make()
        events(t, [P] + [A] * 40)
        # 1回見えて、また消える: 確定しない
        self.assertEqual(events(t, [P, A, P, A, P, A]), [])
        self.assertIs(t.state, State.AWAY)

    def test_short_absence_under_threshold_is_silent(self):
        t = self.make()
        # 9分 (20秒 x 27 = 540秒の連続不在) のあと戻る
        evs = events(t, [P] + [A] * 28 + [P] * 5)
        self.assertEqual(evs, [Event.INITIAL_HOME])
        self.assertIs(t.state, State.HOME)

    def test_threshold_is_measured_from_first_absent_observation(self):
        t = self.make()
        evs = run(t, [P, A, A, A], start=0, step=300)  # t=300 で不在が始まり、t=900 で 600 秒
        self.assertEqual(evs, [(0, Event.INITIAL_HOME), (900, Event.WENT_AWAY)])

    def test_flapping_presence_resets_the_absent_clock(self):
        t = self.make()
        seq = ([P] + [A] * 20 + [P]) * 5  # 400秒ごとに見える
        self.assertEqual(events(t, seq), [Event.INITIAL_HOME])

    def test_no_repeat_greeting_while_home(self):
        t = self.make()
        evs = events(t, [A] + [P] * 100)
        self.assertEqual(evs, [Event.INITIAL_AWAY, Event.ARRIVED])

    def test_network_down_never_means_away(self):
        t = self.make()
        evs = events(t, [P] + [U] * 500)  # 10000秒の断
        self.assertEqual(evs, [Event.INITIAL_HOME])
        self.assertIs(t.state, State.HOME)

    def test_network_recovery_with_phone_present_is_silent(self):
        t = self.make()
        evs = events(t, [P] + [U] * 100 + [P] * 10)
        self.assertEqual(evs, [Event.INITIAL_HOME])

    def test_network_down_restarts_the_absent_clock(self):
        t = self.make()
        # 不在 500 秒 -> ネットワーク断 -> 復旧後の不在。断をまたいで 600 秒に数えない
        seq = [P] + [A] * 25 + [U] + [A] * 25
        self.assertEqual(events(t, seq), [Event.INITIAL_HOME])

    def test_unknown_breaks_arrival_streak(self):
        t = self.make()
        events(t, [P] + [A] * 40)
        self.assertEqual(events(t, [P, U, P]), [])
        self.assertEqual(events(t, [P]), [Event.ARRIVED])

    def test_arrival_after_network_outage_while_away(self):
        t = self.make()
        events(t, [P] + [A] * 40 + [U] * 10)
        self.assertEqual(events(t, [P, P]), [Event.ARRIVED])

    def test_unknown_first_observation_does_not_decide_state(self):
        t = self.make()
        self.assertEqual(events(t, [U, U, U]), [])
        self.assertIsNone(t.state)
        self.assertEqual(events(t, [P]), [Event.INITIAL_HOME])


if __name__ == "__main__":
    unittest.main()
