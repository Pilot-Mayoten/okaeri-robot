"""検知ループ (観測 -> 状態遷移 -> ログ -> フック)。"""

from __future__ import annotations

import logging
import logging.handlers
import sys
import threading
import time
from typing import Callable

from .config import Config
from .detector import Detector, Kind, Obs, State
from .hooks import on_arrive_home

log = logging.getLogger("okaeri")


def setup_logging(cfg: Config) -> None:
    root = logging.getLogger("okaeri")
    root.setLevel(cfg.log_level)
    root.propagate = False
    root.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    root.addHandler(stream)
    if cfg.log_file:
        try:
            fh = logging.handlers.RotatingFileHandler(
                cfg.log_file, maxBytes=cfg.log_max_bytes, backupCount=cfg.log_backup_count,
                encoding="utf-8")
            fh.setFormatter(fmt)
            root.addHandler(fh)
        except OSError as e:
            root.warning("ログファイル %s を開けません (stdout のみに出力します): %s", cfg.log_file, e)


class App:
    def __init__(
        self,
        cfg: Config,
        observe: Callable[[], Obs],
        speak: Callable[[], bool],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg = cfg
        self._observe = observe
        self._speak = speak
        self._clock = clock
        self.detector = Detector(
            away_threshold_sec=cfg.away_threshold_sec,
            arrive_confirm_count=cfg.arrive_confirm_count,
            startup_grace_sec=cfg.startup_grace_sec,
            max_gap_sec=cfg.max_gap_sec,
        )
        self._last_obs = None  # type: Obs | None
        self._next_heartbeat = None  # type: float | None

    def step(self) -> None:
        """1回分の観測と状態更新。例外は外に出さない (ループを止めない)。"""
        now = self._clock()
        try:
            obs = self._observe()
        except Exception:
            log.exception("観測に失敗しました (UNKNOWN として扱い、状態は変えません)")
            obs = Obs.UNKNOWN

        self._log_observation(obs)
        for ev in self.detector.feed(obs, now):
            if ev.kind is Kind.ARRIVED:
                log.info("HOME 帰宅を検知: %s", ev.detail)
                self._arrive()
            elif ev.kind is Kind.WENT_AWAY:
                log.info("HOME -> AWAY 不在と判定: %s", ev.detail)
            elif ev.kind is Kind.INIT_HOME:
                log.info("初期状態 HOME: %s", ev.detail)
            elif ev.kind is Kind.INIT_AWAY:
                log.info("初期状態 AWAY: %s", ev.detail)
            else:
                log.warning("%s", ev.detail)
        self._heartbeat(now)

    def _arrive(self) -> None:
        # 状態は検知側で既に HOME に確定済み。フックが失敗・遅延しても再発声の経路は無い。
        try:
            on_arrive_home(self._speak)
        except Exception:
            log.exception("on_arrive_home() で例外 (検知ループは継続します)")

    def _log_observation(self, obs: Obs) -> None:
        prev = self._last_obs
        self._last_obs = obs
        if obs is prev:
            return
        st = self.detector.state.value
        if obs is Obs.UNKNOWN:
            log.warning("ネットワーク断または観測不能。状態は変更しません (state=%s)", st)
        elif prev is Obs.UNKNOWN and prev is not None:
            log.info("ネットワーク観測が復旧 (state=%s)", st)
        if obs is Obs.PRESENT:
            log.info("iPhone を確認 (state=%s)", st)
        elif obs is Obs.ABSENT:
            log.info("iPhone が見えない (state=%s)", st)

    def _heartbeat(self, now: float) -> None:
        interval = self.cfg.heartbeat_interval_sec
        if interval <= 0:
            return
        if self._next_heartbeat is None:
            self._next_heartbeat = now + interval
            return
        if now >= self._next_heartbeat:
            self._next_heartbeat = now + interval
            log.info("稼働中 state=%s 直近の観測=%s", self.detector.state.value,
                     self._last_obs.value if self._last_obs else "-")

    def run(self, stop: threading.Event) -> None:
        log.info("おかえりロボ v1 起動 (phone=%s)", self.cfg.phone_ip)
        while not stop.is_set():
            self.step()
            stop.wait(self.cfg.poll_interval_sec)
        log.info("停止します")
