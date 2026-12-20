"""在宅/不在の状態遷移。時刻と観測を渡すだけで動く純粋なロジック (テストしやすい)。

SPEC 4章の通り:
  HOME -> AWAY: 連続して away_threshold_sec 見えなかったら不在。喋らない
  AWAY -> HOME: confirm_count 回連続で見えたら帰宅。ここだけ ARRIVED を返す
  最初の確定した観測: その時点の在不在を初期状態にする。喋らない
  UNKNOWN (ネットワーク断): 状態を変えない。不在時間の計測と連続カウントは仕切り直す
  iPhone からの「帰ったよ」通知 (arrive_from_phone): AWAY のときだけ、すぐ HOME に戻して ARRIVED を返す。
    HOME のとき・初期状態がまだ決まっていないときは、何もしない (誤って喋らないため)
"""

from __future__ import annotations

import enum

from .detector import Observation


class State(enum.Enum):
    HOME = "HOME"
    AWAY = "AWAY"


class Event(enum.Enum):
    INITIAL_HOME = "INITIAL_HOME"
    INITIAL_AWAY = "INITIAL_AWAY"
    WENT_AWAY = "WENT_AWAY"
    ARRIVED = "ARRIVED"


class Tracker:
    def __init__(self, away_threshold_sec: float, confirm_count: int):
        self.away_threshold_sec = away_threshold_sec
        self.confirm_count = confirm_count
        self.state: State | None = None
        self._absent_since: float | None = None
        self._streak = 0

    def update(self, obs: Observation, now: float) -> Event | None:
        if obs is Observation.UNKNOWN:
            # ネットワークが落ちている間は何も判断しない。
            # 「見えない時間」にも数えず、帰宅の連続カウントも切る。
            self._absent_since = None
            self._streak = 0
            return None

        present = obs is Observation.PRESENT

        if self.state is None:
            self.state = State.HOME if present else State.AWAY
            return Event.INITIAL_HOME if present else Event.INITIAL_AWAY

        if self.state is State.HOME:
            if present:
                self._absent_since = None
            elif self._absent_since is None:
                self._absent_since = now
            elif now - self._absent_since >= self.away_threshold_sec:
                self.state = State.AWAY
                self._absent_since = None
                self._streak = 0
                return Event.WENT_AWAY
            return None

        # AWAY
        if present:
            self._streak += 1
            if self._streak >= self.confirm_count:
                self.state = State.HOME
                self._streak = 0
                return Event.ARRIVED
        else:
            self._streak = 0
        return None

    def arrive_from_phone(self) -> Event | None:
        """iPhone 自身が「家の Wi-Fi に入った」と知らせてきたとき。

        ping が見えなくても (iPhone の IP が変わったときなど) 帰宅を拾うための入口。
        AWAY のときだけ帰宅として確定する。HOME (すでに在宅) や、初期状態が未確定のときは None。
        """
        if self.state is not State.AWAY:
            return None
        self.state = State.HOME
        self._absent_since = None
        self._streak = 0
        return Event.ARRIVED
