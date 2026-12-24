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
from .phone_ip import PhoneIpKeeper, load_phone_mac, resolve_phone_ip
from .speaker import Speaker, SpeechGate
from .statefile import load_state, save_state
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
        ip_keeper: PhoneIpKeeper | None = None,
        on_went_away: Callable[[], None] | None = None,
        rediscoverer=None,
    ):
        self.cfg = cfg
        self.detector = detector
        self.tracker = tracker
        self.on_arrive_home = on_arrive_home
        self.ip_keeper = ip_keeper
        self.on_went_away = on_went_away
        self.rediscoverer = rediscoverer
        self._last_obs: Observation | None = None
        self._settle_deadline: float | None = None
        # IP 探し直し (v1.6) の計測。_absent_obs_since: ABSENT が続いている開始時刻
        self._absent_obs_since: float | None = None
        self._last_scan_at: float | None = None
        self._last_sweep_at: float | None = None
        self._scan_requested = False
        self._mac_learned_for_ip: str | None = None
        # 前回の在宅/不在を引き継ぐ。iPhone がスリープ中で応答しなくても、再起動のたびに「不在」と
        # 決めつけて、あとから「帰宅」と喋ってしまうことがない。引き継いだら、起動直後の保留 (startup_settle_sec) は要らない
        restored = load_state(cfg.home_state_file)
        if restored is not None and self.tracker.state is None:
            self.tracker.state = restored
            log.info("前回の状態を引き継ぎました: %s", restored.value)
        # 監視スレッド (ping) と受け口のスレッド (iPhone からの通知) が、同じ tracker を触るので守る。
        # ロックを持ったまま、遅い処理 (ping・発声) はしない。
        self._lock = threading.Lock()

    def step(self, now: float) -> Event | None:
        obs = self.detector.observe()
        obs = self._rediscover_if_needed(obs, now)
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
            if event is not None:
                self._persist()  # 状態が変わったときだけ書く
        if event is Event.INITIAL_HOME:
            log.info("初期状態: HOME (在宅)。喋りません")
        elif event is Event.INITIAL_AWAY:
            log.info("初期状態: AWAY (不在)。喋りません")
        elif event is Event.WENT_AWAY:
            log.info("不在と判定しました (次に iPhone が戻ったら帰宅として喋ります)")
            if self.on_went_away is not None:
                try:
                    self.on_went_away()
                except Exception:
                    log.exception("不在時の処理で例外が出ました (監視は続けます)")
        elif event is Event.ARRIVED:
            log.info("帰宅を検知しました")
            try:
                self.on_arrive_home()
            except Exception:
                log.exception("帰宅時の処理で例外が出ました (監視は続けます)")
        return event

    def _rediscover_if_needed(self, obs: Observation, now: float) -> Observation:
        """IP が変わって ping が届かなくなっていたら、MAC で探し直す (v1.6)。

        見つかって ping が通れば、その観測を PRESENT として扱う。
        探し直し自体の失敗で監視を止めない (例外はここで止める)。
        """
        if self.rediscoverer is None:
            return obs
        try:
            if obs is Observation.PRESENT:
                self._absent_obs_since = None
                self._scan_requested = False
                # ping が通っている今のうちに MAC を学習しておく (IP が変わる前に)
                ip = getattr(self.detector, "phone_ip", None)
                if ip and ip != self._mac_learned_for_ip:
                    mac = self.rediscoverer.learn_mac(ip)
                    if mac:
                        self._mac_learned_for_ip = ip
                        if self.ip_keeper is not None:
                            self.ip_keeper.learn_mac(mac)
                return obs
            if obs is not Observation.ABSENT:
                return obs
            if self._absent_obs_since is None:
                self._absent_obs_since = now
            absent_for = now - self._absent_obs_since
            requested = self._scan_requested
            if not requested and absent_for < self.cfg.rediscovery_after_sec:
                return obs
            # 帰宅通知で IP が直らなかった直後はすぐ探す。それ以外は間隔をあける
            min_gap = 30.0 if requested else self.cfg.rediscovery_interval_sec
            if self._last_scan_at is not None and now - self._last_scan_at < min_gap:
                return obs
            # サブネット走査は、在宅のはずのとき・通知直後だけ毎回。
            # AWAY の間は間引く (外出中に共用 Wi-Fi へ走査を繰り返さない)
            sweep = (
                requested
                or self.tracker.state is not State.AWAY
                or self._last_sweep_at is None
                or now - self._last_sweep_at >= self.cfg.rediscovery_away_sweep_interval_sec
            )
            self._last_scan_at = now
            self._scan_requested = False
            if sweep:
                self._last_sweep_at = now
            found = self.rediscoverer.find(sweep=sweep)
            if not found:
                return obs
            if found != getattr(self.detector, "phone_ip", None):
                log.info("iPhone を新しい IP で見つけました (MAC で探し直し)")
                if self.ip_keeper is not None:
                    self.ip_keeper.offer(found)
                else:
                    self.detector.phone_ip = found
            self._absent_obs_since = None
            return Observation.PRESENT
        except Exception:
            log.exception("IP の探し直しで例外が出ました (監視は続けます)")
            return obs

    def phone_arrived(self, phone_ip: object = None) -> tuple[str, str, str]:
        """iPhone 自身からの「家の Wi-Fi に入った」通知。(結果, 理由, phone_ip の扱い) を返す。

        通知に iPhone の IP が添えられていれば、帰宅の判断とは別に、ping の相手を直す
        (在宅中の通知でも直す)。IP の部分が壊れていても、帰宅の判断は止めない。

        ping が iPhone を見失っていても (IP が変わったときなど) 帰宅を拾うための入口。
        Pi が不在 (AWAY) と思っているときだけ帰宅として扱い、喋る。
        すでに在宅 (HOME) と思っているとき・起動直後で状態が未確定のときは、喋らない。
        発声は別スレッドで行う (ほかの発声を待つことがあり、通知への返事を待たせないため)。
        """
        ip_status = "none"
        if self.ip_keeper is not None:
            try:
                ip_status = self.ip_keeper.offer(phone_ip)
            except Exception:
                log.exception("phone_ip の更新で例外が出ました (帰宅の判断は続けます)")
                ip_status = "error"
        if ip_status in ("rejected", "none", "error"):
            # 通知の IP で直らなかった (例: Tailscale 側のアドレスが届いた)。
            # iPhone は今まさに Wi-Fi に入ったところなので、MAC で探し直せば見つかるはず
            self._scan_requested = True
        with self._lock:
            state = self.tracker.state
            if state is None:
                return "ignored", "not_ready", ip_status
            if state is State.HOME:
                return "ignored", "already_home", ip_status
            event = self.tracker.arrive_from_phone()
            if event is not None:
                self._persist()
        if event is not Event.ARRIVED:  # 上で AWAY を確かめたので、通常は来ない
            return "ignored", "not_away", ip_status
        log.info("帰宅を検知しました (iPhone からの通知)")
        threading.Thread(target=self._greet, name="phone-arrival-greeting", daemon=True).start()
        return "greeted", "arrived", ip_status

    def _persist(self) -> None:
        """いまの状態を保存する (ロックを持って呼ぶ。失敗しても例外にならない)。"""
        if self.tracker.state is not None:
            save_state(self.cfg.home_state_file, self.tracker.state)

    def _greet(self) -> None:
        try:
            self.on_arrive_home()
        except Exception:
            log.exception("帰宅時の処理で例外が出ました (監視は続けます)")


def run(cfg: Config, verbose: bool = False) -> int:
    setup_logging(cfg, verbose)
    phone_ip, source = resolve_phone_ip(cfg)
    log.info("おかえりロボ起動 (phone_ip=%s%s)", phone_ip,
             "。iPhone からの通知で直した値を使います" if source == "learned" else "")

    # 帰宅の挨拶と朝ブリーフが、同時に鳴らないようにする (同じゲートを通す)
    gate = SpeechGate(cfg.speech_gap_sec, cfg.speech_lock_file)

    music = None
    if cfg.music_enabled:
        from .music import MusicPlayer

        music = MusicPlayer(cfg)
        log.info("音楽の自動再生を有効にしました (プレイリスト: %s)", cfg.music_playlist)
    speaker = Speaker(cfg, gate=gate, music=music)

    def on_arrive_home() -> None:
        speaker.say()
        if music is not None:
            if cfg.music_start_delay_sec > 0:
                time.sleep(cfg.music_start_delay_sec)
            music.start_auto()
        # v2: ここに照明・エアコンの赤外線操作を足す

    detector = PingDetector(
        phone_ip,
        cfg.network_check_host,
        attempts=cfg.ping_attempts,
        timeout_sec=cfg.ping_timeout_sec,
    )
    # keeper は帰宅通知が無くても作る (MAC 学習と探し直しの保存に使う)
    ip_keeper = PhoneIpKeeper(detector, cfg.phone_ip, cfg.phone_ip_state_file)
    ip_keeper.phone_mac = load_phone_mac(cfg)
    rediscoverer = None
    if cfg.rediscovery_enabled:
        from .rediscovery import PhoneRediscoverer

        rediscoverer = PhoneRediscoverer(
            mac=ip_keeper.phone_mac, ping_timeout_sec=cfg.ping_timeout_sec
        )
        log.info("IP の探し直しを有効にしました (学習済み MAC: %s)",
                 "あり" if rediscoverer.mac else "まだ無い。ping が通ったときに学習します")
    monitor = Monitor(
        cfg,
        detector,
        Tracker(cfg.away_threshold_sec, cfg.arrive_confirm_count),
        on_arrive_home,
        ip_keeper=ip_keeper,
        on_went_away=music.stop_auto if music is not None else None,
        rediscoverer=rediscoverer,
    )
    if music is not None and monitor.tracker.state is not None:
        # 再起動時に在宅でも、音楽は勝手に始めない (次の帰宅から)
        music.set_home(monitor.tracker.state is State.HOME)

    stop = threading.Event()
    receiver = _start_receiver(cfg, gate, monitor, music=music)

    if music is not None:
        # CLI の指示は、監視周期 (ping + 待ち) を待たずにすぐ実行する
        def _music_control_loop() -> None:
            ticks = 0
            while not stop.is_set():
                music.poll_control()
                ticks += 1
                if ticks % 10 == 0:  # 約5秒ごとに再生位置を状態ファイルへ
                    music.refresh_status()
                stop.wait(0.5)

        threading.Thread(target=_music_control_loop, name="music-control", daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    while not stop.is_set():
        try:
            monitor.step(time.monotonic())
        except Exception:
            # 1回の失敗で止めない。状態は変えずに次の周期へ
            log.exception("監視中に例外が出ました (次の周期で再試行します)")
        stop.wait(cfg.poll_interval_sec)

    if music is not None:
        music.shutdown()
    if receiver is not None:
        receiver.shutdown()
    log.info("停止します")
    return 0


def _start_receiver(cfg: Config, gate: SpeechGate, monitor: Monitor, music=None):
    """受け口 (HTTP)。朝ブリーフ、iPhone からの帰宅通知、音楽管理のどれかを使うときだけ始める。
    失敗しても、帰宅の挨拶 (v1) は止めない。"""
    if not cfg.brief_enabled and not cfg.arrive_token and music is None:
        return None
    try:
        from .receiver import start_receiver

        service = None
        if cfg.brief_enabled:
            from .brief import build_service

            def home_state() -> str | None:
                state = monitor.tracker.state  # 監視スレッドが更新する。1回読むだけなので、ロックは要らない
                return state.value if state is not None else None

            service = build_service(cfg, gate, home_state, music=music)
        return start_receiver(
            cfg, service,
            on_phone_arrived=monitor.phone_arrived if cfg.arrive_token else None,
            music=music,
        )
    except Exception:
        log.exception("受け口を始められませんでした。帰宅の挨拶は続けます")
        return None
