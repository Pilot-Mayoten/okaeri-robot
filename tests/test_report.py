import unittest
from datetime import datetime

from okaeri.report import absent_runs, parse, parse_briefs, parse_transitions, render, since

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


BRIEF_LOG = """\
2026-12-20 10:00:03 INFO 朝ブリーフを受け付けました: 日付=2026-12-20 (1500000 バイト、期限 2026-12-20T12:00:00+09:00)
2026-12-20 10:01:41 INFO 朝ブリーフ結果: 再生した [played] 日付=2026-12-20 (98 秒)
2026-12-20 10:01:50 INFO 朝ブリーフ結果: 同じ日付は再生済みのため再生しない [duplicate] 日付=2026-12-20 (前回の状態=played)
2026-12-21 10:00:05 INFO 朝ブリーフ結果: AWAY のためスキップ [skipped_away] 日付=2026-12-21 (状態=AWAY。音声は捨てました)
2026-12-22 10:00:02 WARNING 朝ブリーフ結果: 期限切れのため再生しない [expired] 日付=2026-12-22 (期限 2026-12-22T09:00:00+09:00)
2026-12-23 10:00:09 WARNING 朝ブリーフ結果: 再生に失敗 [failed] 日付=2026-12-23 (mpg123 が失敗しました (終了コード 1): boom)
2026-12-23 10:00:10 INFO 観測: PRESENT
"""


class BriefReportTest(unittest.TestCase):
    def test_parse_all_result_kinds(self):
        briefs = parse_briefs(BRIEF_LOG.splitlines())
        self.assertEqual([b[2] for b in briefs], ["played", "duplicate", "skipped_away", "expired", "failed"])
        self.assertEqual(briefs[0][3], "2026-12-20")
        self.assertEqual(briefs[0][4], "98 秒")
        self.assertEqual(briefs[4][4], "mpg123 が失敗しました (終了コード 1): boom")  # 詳細の括弧も、そのまま

    def test_render_shows_dated_results(self):
        lines = BRIEF_LOG.splitlines()
        out = render(parse(lines), datetime(2026, 12, 23, 11, 0, 0), 1800, briefs=parse_briefs(lines))
        self.assertIn("朝ブリーフの記録", out)
        self.assertIn("12/20 10:01:41 2026-12-20 のブリーフ: 再生した [played]", out)
        self.assertIn("AWAY のためスキップ [skipped_away]", out)
        self.assertIn("期限切れのため再生しない [expired]", out)
        self.assertIn("再生に失敗 [failed]", out)

    def test_section_hidden_when_brief_not_used_and_shown_when_empty(self):
        self.assertNotIn("朝ブリーフ", render([], datetime.now(), 600, briefs=None))
        self.assertIn("朝ブリーフの記録: なし", render([], datetime.now(), 600, briefs=[]))

    def test_window_filter(self):
        lines = BRIEF_LOG.splitlines()
        recent = since(parse_briefs(lines), datetime(2026, 12, 22, 0, 0, 0))
        self.assertEqual([b[2] for b in recent], ["expired", "failed"])

    def test_report_shows_briefs_even_without_observation_log(self):
        out = render([], datetime(2026, 12, 23, 11, 0, 0), 1800, briefs=parse_briefs(BRIEF_LOG.splitlines()))
        self.assertIn("再生した [played]", out)


if __name__ == "__main__":
    unittest.main()
