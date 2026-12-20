"""音楽の自動再生 (v1.4): 帰宅したら挨拶のあとにプレイリストを流す。

決めごと (MUSIC_AUTOPLAY_SPEC.md):
  - 帰宅判定で挨拶を再生した直後、少しあけて開始。前回の続きから、末尾でループ
  - 不在判定で停止。手動停止した場合は、次の帰宅まで自動開始しない
  - 朝ブリーフ・帰宅挨拶の間は一時停止し、終わったら自動再開 (発声が最優先)
  - 音量は音楽専用設定。挨拶・ブリーフの音量設定は変えない
  - 手動操作は CLI (`python3 -m okaeri --music play|pause|stop|next|status`)。
    別プロセスの CLI とは、制御ファイル経由でやり取りする (HTTP は開けない)

再生は曲ごとに mpg123 を起動する。一時停止はプロセスを止めて位置を保存し、
再開は保存した位置 (フレーム単位) から起動し直す。デバイスを掴んだままに
しないので、発声側の再生と競合しない。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Iterator

from .config import Config

log = logging.getLogger("okaeri")

# mp3 の1フレームは1152サンプル。44.1kHz なら約38.28フレーム/秒。
# 再開位置の換算にだけ使うので、多少ずれても問題ない。
FRAMES_PER_SEC = 38.28
FADE_STEPS = 6


def load_playlist(path: str | Path) -> list[Path]:
    """m3u プレイリストを読む。# で始まる行は無視。相対パスはプレイリスト基準。"""
    p = Path(path).expanduser()
    tracks: list[Path] = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        track = Path(line).expanduser()
        if not track.is_absolute():
            track = p.parent / track
        tracks.append(track)
    return tracks


class MusicPlayer:
    def __init__(
        self,
        cfg: Config,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.cfg = cfg
        self._run = run
        self._popen = popen
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.RLock()
        self._tracks: list[Path] = []
        self._index = 0
        self._position = 0.0  # 現在の曲の再生位置 (秒)。再生中は開始時刻から足す
        self._proc: subprocess.Popen | None = None
        self._started_at: float | None = None
        self._generation = 0  # 古い watcher / fade が新しい再生に触らないようにする
        self._manual_stop = False
        self._home: bool | None = None
        self._control_mtime: float | None = None
        self._control_polled = False
        self._load_state()
        with self._lock:
            self._ensure_tracks_locked()
            self._write_status_locked()  # CLI の status が起動直後から読めるように

    # ---------------------------------------------------------------- 状態の保存

    def _state_path(self) -> Path | None:
        return Path(self.cfg.music_state_file) if self.cfg.music_state_file else None

    def _load_state(self) -> None:
        path = self._state_path()
        if path is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if data.get("playlist") != self.cfg.music_playlist:
            return  # プレイリストが変わったら、位置は引き継がない
        try:
            self._index = max(0, int(data.get("index", 0)))
            self._position = max(0.0, float(data.get("position_sec", 0.0)))
            self._manual_stop = bool(data.get("manual_stop", False))
        except (TypeError, ValueError):
            self._index, self._position, self._manual_stop = 0, 0.0, False

    def _save_state_locked(self) -> None:
        path = self._state_path()
        if path is None:
            return
        data = {
            "playlist": self.cfg.music_playlist,
            "index": self._index,
            "position_sec": round(self._current_position_locked(), 1),
            "manual_stop": self._manual_stop,
        }
        try:
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="music-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(tmp, path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
        except OSError as e:
            log.warning("音楽の状態を保存できませんでした: %s", e)
        self._write_status_locked()

    def _write_status_locked(self) -> None:
        if not self.cfg.music_status_file:
            return
        status = self.status_locked()
        try:
            fd, tmp = tempfile.mkstemp(
                dir=Path(self.cfg.music_status_file).parent, prefix="music-status-", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(status, f, ensure_ascii=False)
                os.replace(tmp, self.cfg.music_status_file)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
        except OSError:
            pass

    # ---------------------------------------------------------------- 基本情報

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.music_enabled and self.cfg.music_playlist)

    def _ensure_tracks_locked(self) -> bool:
        if self._tracks:
            return True
        try:
            self._tracks = load_playlist(self.cfg.music_playlist)
        except OSError as e:
            log.warning("音楽プレイリストを読めませんでした (%s): %s", self.cfg.music_playlist, e)
            return False
        if not self._tracks:
            log.warning("音楽プレイリストが空です: %s", self.cfg.music_playlist)
            return False
        self._index %= len(self._tracks)
        return True

    def _current_position_locked(self) -> float:
        if self._proc is not None and self._started_at is not None:
            return self._position + max(0.0, self._clock() - self._started_at)
        return self._position

    def status_locked(self) -> dict:
        track = None
        if self._tracks and 0 <= self._index < len(self._tracks):
            track = self._tracks[self._index].name
        return {
            "enabled": self.enabled,
            "playing": self._proc is not None,
            "track": track,
            "index": self._index,
            "tracks": len(self._tracks),
            "position_sec": round(self._current_position_locked(), 1),
            "manual_stop": self._manual_stop,
            "updated_at": time.time(),
        }

    def status(self) -> dict:
        with self._lock:
            self._ensure_tracks_locked()
            return self.status_locked()

    # ---------------------------------------------------------------- 音量

    def _set_volume(self, percent: int) -> None:
        cfg = self.cfg
        try:
            self._run(
                ["amixer", "-q", "-c", cfg.mixer_card, "sset", cfg.mixer_control, f"{percent}%"],
                check=True, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("音楽の音量を設定できませんでした (そのまま再生します): %s", e)

    def _fade_locked(self, start: int, end: int) -> None:
        """音量をなめらかに変える。新しい操作が来たら (generation が変わったら) やめる。"""
        fade_sec = self.cfg.music_fade_sec
        if fade_sec <= 0 or start == end:
            self._set_volume(end)
            return
        generation = self._generation
        self._set_volume(start)

        def worker() -> None:
            for i in range(1, FADE_STEPS + 1):
                self._sleep(fade_sec / FADE_STEPS)
                with self._lock:
                    if generation != self._generation:
                        return
                self._set_volume(round(start + (end - start) * i / FADE_STEPS))

        threading.Thread(target=worker, name="music-fade", daemon=True).start()

    # ---------------------------------------------------------------- 再生の核

    def _start_locked(self, fade_in: bool = True) -> bool:
        if not self.enabled or not self._ensure_tracks_locked():
            return False
        if self._proc is not None:
            return True
        track = self._tracks[self._index]
        if not track.exists():
            log.warning("音楽ファイルがありません: %s", track.name)
            return False
        self._generation += 1
        generation = self._generation
        cmd = ["mpg123", "-q"]
        if self.cfg.audio_device:
            cmd += ["-a", self.cfg.audio_device]
        skip_frames = int(self._position * FRAMES_PER_SEC)
        if skip_frames > 0:
            cmd += ["-k", str(skip_frames)]
        cmd.append(str(track))
        try:
            proc = self._popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            log.warning("音楽を再生できませんでした (mpg123): %s", e)
            return False
        self._proc = proc
        self._started_at = self._clock()
        if fade_in:
            self._fade_locked(0, self.cfg.music_volume_percent)
        else:
            self._set_volume(self.cfg.music_volume_percent)
        log.info("音楽を再生します: %s (%.0f秒から)", track.name, self._position)
        threading.Thread(
            target=self._watch, args=(proc, generation), name="music-watch", daemon=True
        ).start()
        self._save_state_locked()
        return True

    def _stop_proc_locked(self, save_position: bool = True) -> None:
        """再生プロセスを止める。位置は保存する (再開できるように)。"""
        if self._proc is None:
            return
        if save_position:
            self._position = self._current_position_locked()
        self._generation += 1
        proc, self._proc, self._started_at = self._proc, None, None
        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=3)

    def _watch(self, proc: subprocess.Popen, generation: int) -> None:
        proc.wait()
        with self._lock:
            if generation != self._generation or self._proc is not proc:
                return  # 一時停止・停止で止めた分。次の曲へは進まない
            self._proc = None
            self._started_at = None
            self._index = (self._index + 1) % max(1, len(self._tracks))
            self._position = 0.0
            log.info("音楽: 次の曲へ進みます")
            self._start_locked(fade_in=False)

    # ---------------------------------------------------------------- 操作

    def play(self) -> bool:
        """手動再生。手動停止のラッチも解除する。"""
        with self._lock:
            self._manual_stop = False
            ok = self._start_locked()
            self._save_state_locked()
            return ok

    def pause(self) -> None:
        with self._lock:
            self._stop_proc_locked()
            self._save_state_locked()
            log.info("音楽を一時停止しました")

    def stop(self) -> None:
        """手動停止。次の帰宅まで自動開始しない。"""
        with self._lock:
            self._manual_stop = True
            self._stop_proc_locked()
            self._save_state_locked()
            log.info("音楽を停止しました (次の帰宅まで自動再生しません)")

    def next(self) -> bool:
        with self._lock:
            if not self._ensure_tracks_locked():
                return False
            was_playing = self._proc is not None
            self._stop_proc_locked(save_position=False)
            self._index = (self._index + 1) % len(self._tracks)
            self._position = 0.0
            self._manual_stop = False
            ok = self._start_locked(fade_in=False) if was_playing else True
            self._save_state_locked()
            return ok

    def start_auto(self) -> bool:
        """帰宅時の自動開始。手動停止ラッチは、帰宅を境に解除する。"""
        with self._lock:
            self._home = True
            self._manual_stop = False
            ok = self._start_locked()
            self._save_state_locked()
            return ok

    def stop_auto(self) -> None:
        """不在判定での停止。位置は保存し、次の帰宅で続きから流す。"""
        with self._lock:
            self._home = False
            if self._proc is not None:
                # 不在なので聞く人はいない。フェードは短く済ませて確実に止める
                self._fade_locked(self.cfg.music_volume_percent, 0)
                self._sleep(min(self.cfg.music_fade_sec, 1.0))
                self._stop_proc_locked()
                log.info("不在のため音楽を停止しました")
            self._save_state_locked()

    def set_home(self, home: bool) -> None:
        with self._lock:
            self._home = home

    @contextlib.contextmanager
    def suspended_for_speech(self) -> Iterator[None]:
        """発声 (挨拶・朝ブリーフ) の間、音楽を止めて、終わったら再開する。

        音楽が再生中でなかった場合は何もしない。再開は、在宅でなく
        なっていないこと・手動停止されていないことを確かめてから。
        """
        with self._lock:
            was_playing = self._proc is not None
            if was_playing:
                self._stop_proc_locked()
                self._save_state_locked()
                log.info("発声のため音楽を一時停止しました")
        try:
            yield
        finally:
            if was_playing:
                with self._lock:
                    if self._home is not False and not self._manual_stop:
                        if self._start_locked(fade_in=False):
                            log.info("発声が終わったので音楽を再開しました")

    def refresh_status(self) -> None:
        """状態ファイルを最新にする (再生位置が CLI から見えるように)。"""
        with self._lock:
            self._write_status_locked()

    def shutdown(self) -> None:
        with self._lock:
            self._stop_proc_locked()
            self._save_state_locked()

    # ---------------------------------------------------------------- CLI との連携

    def poll_control(self) -> None:
        """制御ファイルに新しい指示があれば実行する (監視ループから定期的に呼ぶ)。"""
        if not self.cfg.music_control_file:
            return
        path = Path(self.cfg.music_control_file)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            self._control_polled = True
            return
        if not self._control_polled:
            # 起動前に書かれた古い指示は実行しない
            self._control_polled = True
            self._control_mtime = mtime
            return
        if mtime == self._control_mtime:
            return
        self._control_mtime = mtime
        try:
            command = json.loads(path.read_text(encoding="utf-8")).get("command", "")
        except (OSError, ValueError, AttributeError):
            log.warning("音楽の制御ファイルを読めませんでした")
            return
        log.info("音楽の指示を受けました: %s", command)
        actions = {"play": self.play, "pause": self.pause, "stop": self.stop, "next": self.next}
        action = actions.get(command)
        if action is None:
            log.warning("知らない音楽の指示です: %s", command)
            return
        try:
            action()
        except Exception:
            log.exception("音楽の指示の実行で例外が出ました (監視は続けます)")
        with self._lock:
            self._write_status_locked()


def send_command(cfg: Config, command: str) -> dict:
    """CLI 側: 制御ファイルに指示を書き、状態ファイルの更新を待って返す。"""
    if command == "status":
        return read_status(cfg)
    if not cfg.music_control_file:
        raise RuntimeError("music_control_file が設定されていません")
    path = Path(cfg.music_control_file)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="music-control-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"command": command, "at": time.time()}, f)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    deadline = time.time() + 10
    while time.time() < deadline:
        time.sleep(0.2)
        status = read_status(cfg, missing_ok=True)
        if status and status.get("updated_at", 0) >= path.stat().st_mtime - 1:
            return status
    return read_status(cfg)


def read_status(cfg: Config, missing_ok: bool = False) -> dict:
    if not cfg.music_status_file:
        if missing_ok:
            return {}
        raise RuntimeError("music_status_file が設定されていません")
    try:
        return json.loads(Path(cfg.music_status_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        if missing_ok:
            return {}
        raise RuntimeError(
            "音楽の状態ファイルがありません。サービスが起動しているか、"
            "music_enabled と music_playlist の設定を確認してください"
        ) from None
