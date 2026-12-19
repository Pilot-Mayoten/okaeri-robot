import unittest
from datetime import datetime

from okaeri.report import absent_runs, parse, parse_transitions, render, since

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

    def test_transitions_are_listed(self):
        lines = SAMPLE.splitlines() + [
            "2026-12-19 06:30:00 INFO 不在と判定しました (次に iPhone が戻ったら帰宅として喋ります)",
            "2026-12-19 07:00:05 INFO 帰宅を検知しました",
        ]
        tr = parse_transitions(lines)
        self.assertEqual([label for _, label in tr], ["不在と判定", "帰宅を検知 (喋った)"])
        out = render(parse(lines), datetime(2026, 12, 19, 7, 1, 0), 600, transitions=tr)
        self.assertIn("06:30:00 不在と判定", out)
        self.assertIn("07:00:05 帰宅を検知 (喋った)", out)

    def test_no_transitions_is_stated_explicitly(self):
        events = parse(SAMPLE.splitlines())
        out = render(events, datetime(2026, 12, 19, 6, 2, 45), 600, transitions=[])
        self.assertIn("不在・帰宅の記録: なし", out)

    def test_no_transitions_shown_even_when_never_absent(self):
        events = parse(["2026-12-19 06:00:00 INFO 観測: PRESENT"])
        out = render(events, datetime(2026, 12, 19, 7, 0, 0), 600, transitions=[])
        self.assertIn("ABSENT の区間はありませんでした", out)
        self.assertIn("不在・帰宅の記録: なし", out)

    def test_since_drops_older_records_and_says_so(self):
        lines = SAMPLE.splitlines() + [
            "2026-12-19 06:30:00 INFO 不在と判定しました (次に iPhone が戻ったら帰宅として喋ります)",
        ]
        start = datetime(2026, 12, 19, 6, 0, 0)
        events, tr = since(parse(lines), start), since(parse_transitions(lines), start)
        # 05:53 からの 439 秒の区間 (05:53 開始) は窓の外。窓内の ABSENT は 06:01:12 以降だけ
        out = render(events, datetime(2026, 12, 19, 6, 40, 0), 600, transitions=tr, window_hours=1)
        self.assertIn("直近 1 時間", out)
        self.assertNotIn("7分19秒", out)
        self.assertIn("06:30:00 不在と判定", out)

    def test_empty_log(self):
        self.assertIn("ありません", render([], datetime.now(), 600))


if __name__ == "__main__":
    unittest.main()
