import unittest
from datetime import datetime

from okaeri.report import absent_runs, parse, render

SAMPLE = """\
2026-12-19 05:52:21 INFO 観測: ABSENT
2026-12-19 05:52:41 INFO 観測: PRESENT
2026-12-19 05:53:07 INFO 観測: ABSENT
2026-12-19 06:00:26 INFO 観測: PRESENT
2026-12-19 06:01:12 INFO 観測: ABSENT
2026-12-19 06:01:59 INFO 観測: PRESENT
2026-12-19 06:02:25 INFO 観測: ABSENT
2026-12-19 06:02:30 INFO 初期状態: HOME (在宅)。喋りません
"""


class ReportTest(unittest.TestCase):
    def test_longest_run_matches_hand_calculation(self):
        events = parse(SAMPLE.splitlines())
        now = datetime(2026, 12, 19, 6, 2, 45)
        runs = absent_runs(events, now)
        self.assertEqual(max(r[1] for r in runs), 439)  # 05:53:07 -> 06:00:26
        ongoing = [r for r in runs if r[2]]
        self.assertEqual(len(ongoing), 1)
        self.assertEqual(ongoing[0][1], 20)  # 06:02:25 -> 06:02:45

    def test_unknown_ends_an_absent_run(self):
        events = parse([
            "2026-12-19 06:00:00 INFO 観測: ABSENT",
            "2026-12-19 06:03:00 INFO 観測: UNKNOWN",
            "2026-12-19 06:10:00 INFO 観測: ABSENT",
        ])
        runs = absent_runs(events, datetime(2026, 12, 19, 6, 11, 0))
        self.assertEqual([r[1] for r in runs], [180, 60])

    def test_render_warns_when_threshold_is_close_or_exceeded(self):
        events = parse(SAMPLE.splitlines())
        now = datetime(2026, 12, 19, 6, 2, 45)
        self.assertIn("余裕が少ない", render(events, now, 600))
        self.assertIn("閾値以上の区間", render(events, now, 400))
        self.assertIn("余裕があります", render(events, now, 3600))

    def test_empty_log(self):
        self.assertIn("ありません", render([], datetime.now(), 600))


if __name__ == "__main__":
    unittest.main()
