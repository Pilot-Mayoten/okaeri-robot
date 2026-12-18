"""在不在の状態遷移 (純粋ロジック。時計も I/O も持たない)。

SPEC.md 4章の状態遷移を実装する。

  HOME -> AWAY : 観測が連続して away_threshold_sec 以上「不在」
  AWAY -> HOME : 連続 arrive_confirm_count 回「在」 => 帰宅 (ここだけ ARRIVED を返す)
  起動直後    : その時点の在不在を初期状態にする (ARRIVED は返さない)

「喋る」のは ARRIVED イベントだけ。それ以外の経路では絶対に喋らない。

誤作動で喋らないための設計:
  * UNKNOWN (ネットワーク断・観測失敗) の観測は状態を変えず、連続性
    (不在の継続時間・帰宅の連続回数) をリセットする。
    => 回線瞬断やルーター再起動をまたいだ「不在時間」は積算されない。
  * 観測の間隔が空きすぎた場合 (プロセス停止・システム停止) も同様に連続性をリセットする。
  * 起動直後は startup_grace_sec の間、「不在」でも AWAY に確定せず在を待つ。
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import List, Optional


class Obs(enum.Enum):
    PRESENT = "PRESENT"  # iPhone が見えた
    ABSENT = "ABSENT"    # ネットワークは生きているが iPhone が見えない
    UNKNOWN = "UNKNOWN"  # ネットワーク断・観測失敗 (在不在について何も言えない)


class State(enum.Enum):
    STARTING = "STARTING"  # 起動直後。初期状態を決めている最中
    HOME = "HOME"
    AWAY = "AWAY"


class Kind(enum.Enum):
    INIT_HOME = "INIT_HOME"  # 起動時に在宅と判定 (喋らない)
    INIT_AWAY = "INIT_AWAY"  # 起動時に不在と判定 (喋らない)
    WENT_AWAY = "WENT_AWAY"  # HOME -> AWAY (喋らない)
    ARRIVED = "ARRIVED"      # AWAY -> HOME (1回だけ喋る)
    GAP = "GAP"              # 観測の間隔が空いたので連続性をリセットした


@dataclass(frozen=True)
class Event:
    kind: Kind
    detail: str = ""


class Detector:
    def __init__(
        self,
        away_threshold_sec: float,
        arrive_confirm_count: int,
        startup_grace_sec: float,
        max_gap_sec: float,
    ) -> None:
        self.away_threshold_sec = away_threshold_sec
        self.arrive_confirm_count = arrive_confirm_count
        self.startup_grace_sec = startup_grace_sec
        self.max_gap_sec = max_gap_sec

        self.state = State.STARTING
        self._grace_start: Optional[float] = None
        self._absent_since: Optional[float] = None
        self._streak = 0
        self._last_feed: Optional[float] = None

    def _reset_continuity(self) -> None:
        self._grace_start = None
        self._absent_since = None
        self._streak = 0

    def feed(self, obs: Obs, now: float) -> List[Event]:
        """観測を1件与える。now は単調増加クロック (time.monotonic) の値。"""
        events: List[Event] = []

        if self._last_feed is not None and now - self._last_feed > self.max_gap_sec:
            events.append(Event(
                Kind.GAP, f"観測間隔が {now - self._last_feed:.0f}秒 空いたため連続性をリセット"))
            self._reset_continuity()
        self._last_feed = now

        if obs is Obs.UNKNOWN:
            self._reset_continuity()
            return events

        if self.state is State.STARTING:
            self._feed_starting(obs, now, events)
        elif self.state is State.HOME:
            self._feed_home(obs, now, events)
        else:
            self._feed_away(obs, events)
        return events

    def _feed_starting(self, obs: Obs, now: float, events: List[Event]) -> None:
        if obs is Obs.PRESENT:
            self.state = State.HOME
            self._reset_continuity()
            events.append(Event(Kind.INIT_HOME, "起動時に iPhone を確認 (喋らない)"))
            return
        if self._grace_start is None:
            self._grace_start = now
        waited = now - self._grace_start
        if waited >= self.startup_grace_sec:
            self.state = State.AWAY
            self._reset_continuity()
            events.append(Event(
                Kind.INIT_AWAY, f"起動後 {waited:.0f}秒 iPhone が見えないため不在で開始 (喋らない)"))

    def _feed_home(self, obs: Obs, now: float, events: List[Event]) -> None:
        if obs is Obs.PRESENT:
            self._absent_since = None
            return
        if self._absent_since is None:
            self._absent_since = now
        elapsed = now - self._absent_since
        if elapsed >= self.away_threshold_sec:
            self.state = State.AWAY
            self._reset_continuity()
            events.append(Event(Kind.WENT_AWAY, f"{elapsed:.0f}秒 連続で不在 (喋らない)"))

    def _feed_away(self, obs: Obs, events: List[Event]) -> None:
        if obs is Obs.ABSENT:
            self._streak = 0
            return
        self._streak += 1
        if self._streak >= self.arrive_confirm_count:
            self.state = State.HOME
            self._reset_continuity()
            events.append(Event(Kind.ARRIVED, f"{self.arrive_confirm_count}回連続で iPhone を確認"))
