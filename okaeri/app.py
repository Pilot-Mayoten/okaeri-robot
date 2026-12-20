"""監視ループ。観測 -> 状態遷移 -> 帰宅時だけ on_arrive_home()。"""

from __future__ import annotations

import logging
import logging.handlers
import signal
import sys
import threading
import time
from typing import Callable

from .config import Config
from .detector import Observation, PingDetector
from .speaker import Speaker, SpeechGate
from .tracker import Event, State, Tracker

log = logging.getLogger("okaeri")


def setup_logging(cfg: Config, verbose: bool = False) -> None:
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if cfg.log_file:
        # ログが無限に増えないよう、サイズで切り替えて古いものを捨てる
        handlers.append(
            logging.handlers.RotatingFileHandler(
                cfg.log_file,
                maxBytes=cfg.log_max_bytes,
                backupCount=cfg.log_backup_count,
                encoding="utf-8",
            )
        )
    log.handlers.clear()
    for h in handlers:
        h.setFormatter(fmt)
        log.addHandler(h)


class Monitor:
    def __init__(
        self,
        cfg: Config,
        detector: PingDetector,
        tracker: Tracker,
        on_arrive_home: Callable[[], None],
    ):
        self.cfg = cfg
        self.detector = detector
        self.tracker = tracker
        self.on_arrive_home = on_arrive_home
        self._last_obs: Observation | None = None
        self._settle_deadline: float | None = None
        # 監視スレッド (ping) と受け口のスレッド (iPhone からの通知) が、同じ tracker を触るので守る。
        # ロックを持ったまま、遅い処理 (ping・発声) はしない。
        self._lock = threading.Lock()

    def step(self, now: float) -> Event | None:
        obs = self.detector.observe()
        if obs is not self._last_obs:
            log.info("観測: %s", obs.value)
            self._last_obs = obs

        # 起動直後は、iPhone がスリープ中で ping を取りこぼしただけの可能性がある。
        # 初期状態が決まるまでは、ネットワークが生きてから startup_settle_sec の間、
        # 「見えない」を結論にせず、見えるのを待つ (再起動で誤って喋らないため)。
        if self.tracker.state is None and obs is not Observation.UNKNOWN:
            if self._settle_deadline is None:
                self._settle_deadline = now + self.cfg.startup_settle_sec
            if obs is Observation.ABSENT and now < self._settle_deadline:
                return None

        with self._lock:
            event = self.tracker.update(obs, now)
        if event is Event.INITIAL_HOME:
            log.info("初期状態: HOME (在宅)。喋りません")
        elif event is Event.INITIAL_AWAY:
            log.info("初期状態: AWAY (不在)。喋りません")
        elif event is Event.WENT_AWAY:
            log.info("不在と判定しました (次に iPhone が戻ったら帰宅として喋ります)")
        elif event is Event.ARRIVED:
            log.info("帰宅を検知しました")
            try:
                self.on_arrive_home()
            except Exception:
                log.exception("帰宅時の処理で例外が出ました (監視は続けます)")
        return event

    def phone_arrived(self) -> tuple[str, str]:
        """iPhone 自身からの「家の Wi-Fi に入った」通知。(結果, 理由) を返す。

        ping が iPhone を見失っていても (IP が変わったときなど) 帰宅を拾うための入口。
        Pi が不在 (AWAY) と思っているときだけ帰宅として扱い、喋る。
        すでに在宅 (HOME) と思っているとき・起動直後で状態が未確定のときは、喋らない。
        発声は別スレッドで行う (ほかの発声を待つことがあり、通知への返事を待たせないため)。
        """
        with self._lock:
            state = self.tracker.state
            if state is None:
                return "ignored", "not_ready"
            if state is State.HOME:
                return "ignored", "already_home"
            event = self.tracker.arrive_from_phone()
        if event is not Event.ARRIVED:  # 上で AWAY を確かめたので、通常は来ない
            return "ignored", "not_away"
        log.info("帰宅を検知しました (iPhone からの通知)")
        threading.Thread(target=self._greet, name="phone-arrival-greeting", daemon=True).start()
        return "greeted", "arrived"

    def _greet(self) -> None:
        try:
            self.on_arrive_home()
        except Exception:
            log.exception("帰宅時の処理で例外が出ました (監視は続けます)")


def run(cfg: Config, verbose: bool = False) -> int:
    setup_logging(cfg, verbose)
    log.info("おかえりロボ起動 (phone_ip=%s)", cfg.phone_ip)

    # 帰宅の挨拶と朝ブリーフが、同時に鳴らないようにする (同じゲートを通す)
    gate = SpeechGate(cfg.speech_gap_sec, cfg.speech_lock_file)
    speaker = Speaker(cfg, gate=gate)

    def on_arrive_home() -> None:
        speaker.say()
        # v2: ここに照明・エアコンの赤外線操作を足す

    monitor = Monitor(
        cfg,
        PingDetector(
            cfg.phone_ip,
            cfg.network_check_host,
            attempts=cfg.ping_attempts,
            timeout_sec=cfg.ping_timeout_sec,
        ),
        Tracker(cfg.away_threshold_sec, cfg.arrive_confirm_count),
        on_arrive_home,
    )

    receiver = _start_receiver(cfg, gate, monitor)

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    while not stop.is_set():
        try:
            monitor.step(time.monotonic())
        except Exception:
            # 1回の失敗で止めない。状態は変えずに次の周期へ
            log.exception("監視中に例外が出ました (次の周期で再試行します)")
        stop.wait(cfg.poll_interval_sec)

    if receiver is not None:
        receiver.shutdown()
    log.info("停止します")
    return 0


def _start_receiver(cfg: Config, gate: SpeechGate, monitor: Monitor):
    """受け口 (HTTP)。朝ブリーフ (v1.1) か、iPhone からの帰宅通知のどちらかを使うときだけ始める。
    失敗しても、帰宅の挨拶 (v1) は止めない。"""
    if not cfg.brief_enabled and not cfg.arrive_token:
        return None
    try:
        from .receiver import start_receiver

        service = None
        if cfg.brief_enabled:
            from .brief import build_service

            def home_state() -> str | None:
                state = monitor.tracker.state  # 監視スレッドが更新する。1回読むだけなので、ロックは要らない
                return state.value if state is not None else None

            service = build_service(cfg, gate, home_state)
        return start_receiver(cfg, service, on_phone_arrived=monitor.phone_arrived if cfg.arrive_token else None)
    except Exception:
        log.exception("受け口を始められませんでした。帰宅の挨拶は続けます")
        return None
