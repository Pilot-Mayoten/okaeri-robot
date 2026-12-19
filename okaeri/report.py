"""観測ログから、iPhone が見えなかった時間 (ABSENT の連続) を集計する。

「不在」と判定されるのは away_threshold_sec 以上 ABSENT が続いたとき。
iPhone はスリープ中に ping に応答しないことがあるので、実際にどれだけ見えない時間が
あるかを測って、threshold に余裕があるかを確かめるために使う。
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

LINE = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) INFO 観測: (PRESENT|ABSENT|UNKNOWN)")
TRANSITION = re.compile(
    r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) INFO (不在と判定しました|帰宅を検知しました)"
)
BRIEF = re.compile(
    r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \w+ 朝ブリーフ結果: (.+?) \[(\w+)\] 日付=(\d{4}-\d\d-\d\d)(?: \((.*)\))?$"
)
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def parse(lines) -> list[tuple[datetime, str]]:
    events = []
    for line in lines:
        m = LINE.search(line)
        if m:
            events.append((datetime.strptime(m.group(1), TIME_FORMAT), m.group(2)))
    events.sort(key=lambda e: e[0])
    return events


def parse_transitions(lines) -> list[tuple[datetime, str]]:
    """「不在と判定」「帰宅を検知」の記録。帰宅の行は、喋った時のものでもある。"""
    out = []
    for line in lines:
        m = TRANSITION.search(line)
        if m:
            label = "不在と判定" if m.group(2).startswith("不在") else "帰宅を検知 (喋った)"
            out.append((datetime.strptime(m.group(1), TIME_FORMAT), label))
    out.sort(key=lambda e: e[0])
    return out


def parse_briefs(lines) -> list[tuple[datetime, str, str, str, str]]:
    """朝ブリーフの結果の記録。(日時, 結果の説明, 結果コード, ブリーフの日付, 詳細)"""
    out = []
    for line in lines:
        m = BRIEF.search(line.rstrip())
        if m:
            out.append((datetime.strptime(m.group(1), TIME_FORMAT), m.group(2), m.group(3), m.group(4), m.group(5) or ""))
    out.sort(key=lambda e: e[0])
    return out


def since(items, start: datetime):
    """start 以降の記録だけを残す。(events も transitions も、先頭が時刻のタプル)"""
    return [x for x in items if x[0] >= start]


def absent_runs(events, now: datetime) -> list[tuple[datetime, float, bool]]:
    """ABSENT の連続区間を (開始, 秒数, 継続中か) で返す。

    ログは観測が変わった時だけ記録されるので、区間は ABSENT の行から、
    次に別の観測 (PRESENT / UNKNOWN) に変わった行までになる。
    """
    runs = []
    start = None
    for t, obs in events:
        if obs == "ABSENT":
            if start is None:
                start = t
        elif start is not None:
            runs.append((start, (t - start).total_seconds(), False))
            start = None
    if start is not None:
        runs.append((start, (now - start).total_seconds(), True))
    return runs


def _mmss(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}分{sec % 60:02d}秒"


def _transitions_block(transitions) -> list[str]:
    if transitions is None:
        return []
    if not transitions:
        return ["", "不在・帰宅の記録: なし (この期間は、不在にも帰宅にもなっていません)"]
    return ["", "不在・帰宅の記録:"] + [f"  {t:%m/%d %H:%M:%S} {label}" for t, label in transitions]


def _briefs_block(briefs) -> list[str]:
    """朝ブリーフの結果。None なら出さない (朝ブリーフを使っていない)。"""
    if briefs is None:
        return []
    if not briefs:
        return ["", "朝ブリーフの記録: なし"]
    counts: dict[str, int] = {}
    for _, _, code, _, _ in briefs:
        counts[code] = counts.get(code, 0) + 1
    summary = " / ".join(f"{code} {n}" for code, n in counts.items())
    lines = ["", f"朝ブリーフの記録 ({summary}):"]
    for t, label, code, date, detail in briefs:
        tail = f"  {detail}" if detail else ""
        lines.append(f"  {t:%m/%d %H:%M:%S} {date} のブリーフ: {label} [{code}]{tail}")
    return lines


def render(
    events,
    now: datetime,
    threshold_sec: float,
    top: int = 5,
    transitions=None,
    window_hours: float | None = None,
    briefs=None,
) -> str:
    if not events:
        return "\n".join(
            ["観測ログがありません。サービスを動かして、しばらくしてからもう一度実行してください。"]
            + _briefs_block(briefs)
        )
    runs = absent_runs(events, now)
    scope = f"直近 {window_hours:g} 時間" if window_hours else "全期間"
    lines = [
        f"観測ログ ({scope}): {events[0][0]:%Y-%m-%d %H:%M} 〜 {events[-1][0]:%Y-%m-%d %H:%M}"
        f" (ABSENT が続いた区間: {len(runs)} 回)",
        f"「不在」と判定されるのは、ABSENT が {int(threshold_sec)} 秒 ({_mmss(threshold_sec)}) 以上続いたとき",
    ]
    if not runs:
        lines.append("ABSENT の区間はありませんでした。")
        return "\n".join(lines + _transitions_block(transitions) + _briefs_block(briefs))
    lines.append("")
    lines.append(f"長かった順に上位 {min(top, len(runs))} 件:")
    for i, (start, sec, ongoing) in enumerate(sorted(runs, key=lambda r: -r[1])[:top], 1):
        margin = threshold_sec - sec
        verdict = f"余裕 {_mmss(margin)}" if margin > 0 else "※ 閾値を超えています (不在と判定されます)"
        tail = " (継続中)" if ongoing else ""
        lines.append(f"  {i}. {start:%m/%d %H:%M:%S} から {_mmss(sec)}{tail}  {verdict}")
    longest = max(r[1] for r in runs)
    lines.append("")
    if longest >= threshold_sec:
        lines.append("→ 閾値以上の区間があります。在宅のまま「不在」と判定され、あとで誤って喋る可能性があります。")
    elif longest >= threshold_sec * 0.6:
        lines.append("→ 閾値に近い区間があります。余裕が少ないので、away_threshold_sec を大きくするか、")
        lines.append("  poll_interval_sec を小さくして、iPhone が起きた瞬間を拾いやすくすることを検討してください。")
    else:
        lines.append("→ 閾値に対して余裕があります。")
    return "\n".join(lines + _transitions_block(transitions) + _briefs_block(briefs))


def read_log_lines(log_file: str) -> list[str]:
    """ローテーションされた古いログ (okaeri.log.3 ... okaeri.log) も、古い順に読む。"""
    base = Path(log_file)
    paths = sorted(base.parent.glob(base.name + ".*"), key=lambda p: p.suffix, reverse=True)
    paths = [p for p in paths if p.suffix[1:].isdigit()] + [base]
    lines: list[str] = []
    for p in paths:
        try:
            lines.extend(p.read_text(encoding="utf-8").splitlines())
        except FileNotFoundError:
            pass
    return lines
