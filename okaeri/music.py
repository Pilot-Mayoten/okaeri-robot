"""音楽の自動再生 (v1.4) と音楽管理 (v1.5)。

決めごと:
  - 帰宅判定で挨拶を再生した直後、少しあけて既定アルバムを開始。前回の続きから、末尾でループ
  - 不在判定で停止。手動停止した場合は、次の帰宅まで自動開始しない
  - 朝ブリーフ・帰宅挨拶の間は一時停止し、終わったら自動再開 (発声が最優先)
  - 音量は音楽専用設定。挨拶・ブリーフの音量設定は変えない
  - 手動操作は CLI (`python3 -m okaeri --music play|pause|stop|next|previous|status`) と
    音楽管理 API (receiver.py) の両方からできる
  - アルバムは music_library_dir の各サブフォルダにある playlist.m3u。
    album.json ({"title": ..., "artist": ...}) があれば表示名に使う

再生は曲ごとに mpg123 を起動する。一時停止はプロセスを止めて位置を保存し、
再開は保存した位置 (フレーム単位) から起動し直す。デバイスを掴んだままに
しないので、発声側の再生と競合しない。
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from .config import Config

log = logging.getLogger("okaeri")

# mp3 の1フレームは1152サンプル。44.1kHz なら約38.28フレーム/秒。
# 再開位置の換算にだけ使うので、多少ずれても問題ない。
FRAMES_PER_SEC = 38.28
FADE_STEPS = 6
PAIRING_CODE_TTL_SEC = 600
PAIRING_MAX_FAILURES = 5


@dataclass(frozen=True)
class TrackInfo:
    path: Path
    title: str
    duration_sec: float | None = None


@dataclass(frozen=True)
class AlbumInfo:
    album_id: str
    title: str
    artist: str
    playlist: Path
    tracks: tuple[TrackInfo, ...]


def parse_playlist(path: str | Path) -> list[TrackInfo]:
    """m3u プレイリストを読む。#EXTINF の長さと曲名も拾う。相対パスはプレイリスト基準。"""
    p = Path(path).expanduser()
    tracks: list[TrackInfo] = []
    pending_title: str | None = None
    pending_duration: float | None = None
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            meta = line[len("#EXTINF:"):]
            duration, _, title = meta.partition(",")
            try:
                pending_duration = float(duration)
            except ValueError:
                pending_duration = None
            pending_title = title.strip() or None
            continue
        if line.startswith("#"):
            continue
        track = Path(line).expanduser()
        if not track.is_absolute():
            track = p.parent / track
        tracks.append(TrackInfo(
            path=track,
            title=pending_title or track.stem,
            duration_sec=pending_duration,
        ))
        pending_title = None
        pending_duration = None
    return tracks


def load_playlist(path: str | Path) -> list[Path]:
    return [track.path for track in parse_playlist(path)]


def _album_metadata(album_dir: Path, tracks: list[TrackInfo]) -> tuple[str, str]:
    title = album_dir.name.replace("-", " ").replace("_", " ").strip() or album_dir.name
    artist = ""
    if tracks and " - " in tracks[0].title:
        artist = tracks[0].title.split(" - ", 1)[0].strip()
    try:
        data = json.loads((album_dir / "album.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict):
        if isinstance(data.get("title"), str) and data["title"].strip():
            title = data["title"].strip()
        if isinstance(data.get("artist"), str) and data["artist"].strip():
            artist = data["artist"].strip()
    return title, artist


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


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
        self._tracks: list[TrackInfo] = []
        self._tracks_playlist: str | None = None
        self._playlist = cfg.music_playlist
        self._default_playlist = cfg.music_playlist
        self._volume_percent = cfg.music_volume_percent
        self._autoplay_enabled = cfg.music_autoplay_enabled
        self._mono_enabled = cfg.music_mono_enabled
        self._positions: dict[str, dict[str, float | int]] = {}
        self._index = 0
        self._position = 0.0  # 現在の曲の再生位置 (秒)。再生中は開始時刻から足す
        self._proc: subprocess.Popen | None = None
        self._started_at: float | None = None
        self._generation = 0  # 古い watcher が新しい再生に触らないようにする
        self._fade_generation = 0  # 古いフェードが新しい音量に触らないようにする
        self._manual_stop = False
        self._home: bool | None = None
        self._control_mtime: float | None = None
        self._control_polled = False
        self._pairing_failures = 0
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
        if not isinstance(data, dict):
            return
        # 音量と自動再生のオン・オフは、config の既定アルバムが変わっても引き継ぐ
        try:
            volume = int(data.get("volume_percent", self._volume_percent))
            if 0 <= volume <= 100:
                self._volume_percent = volume
        except (TypeError, ValueError):
            pass
        if isinstance(data.get("autoplay_enabled"), bool):
            self._autoplay_enabled = data["autoplay_enabled"]
        if isinstance(data.get("mono_enabled"), bool):
            self._mono_enabled = data["mono_enabled"]
        # config.toml の music_playlist を手で変えたら、そちらを新しい既定として優先する
        if data.get("config_playlist", self.cfg.music_playlist) != self.cfg.music_playlist:
            return
        playlist = data.get("playlist")
        default_playlist = data.get("default_playlist")
        if isinstance(playlist, str) and playlist:
            self._playlist = playlist
        if isinstance(default_playlist, str) and default_playlist:
            self._default_playlist = default_playlist
        positions = data.get("positions")
        if isinstance(positions, dict):
            for key, value in positions.items():
                if not isinstance(key, str) or not isinstance(value, dict):
                    continue
                try:
                    self._positions[key] = {
                        "index": max(0, int(value.get("index", 0))),
                        "position_sec": max(0.0, float(value.get("position_sec", 0.0))),
                    }
                except (TypeError, ValueError):
                    continue
        try:
            self._index = max(0, int(data.get("index", 0)))
            self._position = max(0.0, float(data.get("position_sec", 0.0)))
            self._manual_stop = bool(data.get("manual_stop", False))
        except (TypeError, ValueError):
            self._index, self._position, self._manual_stop = 0, 0.0, False
        # 旧形式 (v1.4) の状態は、config のプレイリストと一致するときだけ位置を引き継ぐ
        if "config_playlist" not in data and data.get("playlist") != self.cfg.music_playlist:
            self._playlist = self.cfg.music_playlist
            self._default_playlist = self.cfg.music_playlist
            self._index, self._position, self._manual_stop = 0, 0.0, False

    def _remember_position_locked(self) -> None:
        if self._playlist:
            self._positions[self._playlist] = {
                "index": self._index,
                "position_sec": round(self._current_position_locked(), 1),
            }

    def _save_state_locked(self) -> None:
        self._remember_position_locked()
        path = self._state_path()
        if path is not None:
            data = {
                "config_playlist": self.cfg.music_playlist,
                "playlist": self._playlist,
                "default_playlist": self._default_playlist,
                "index": self._index,
                "position_sec": round(self._current_position_locked(), 1),
                "manual_stop": self._manual_stop,
                "volume_percent": self._volume_percent,
                "autoplay_enabled": self._autoplay_enabled,
                "mono_enabled": self._mono_enabled,
                "positions": self._positions,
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

    # ---------------------------------------------------------------- ライブラリ

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.music_enabled and self._playlist)

    def _album_for_playlist(self, playlist: str | Path) -> AlbumInfo | None:
        p = Path(playlist).expanduser()
        try:
            tracks = parse_playlist(p)
        except OSError:
            return None
        if not tracks:
            return None
        title, artist = _album_metadata(p.parent, tracks)
        return AlbumInfo(
            album_id=p.parent.name or p.stem,
            title=title,
            artist=artist,
            playlist=p,
            tracks=tuple(tracks),
        )

    def _albums_locked(self) -> list[AlbumInfo]:
        albums: dict[str, AlbumInfo] = {}
        library = Path(self.cfg.music_library_dir).expanduser() if self.cfg.music_library_dir else None
        if library is not None and library.is_dir():
            for child in sorted(library.iterdir(), key=lambda p: p.name.lower()):
                if not child.is_dir():
                    continue
                playlist = child / "playlist.m3u"
                if not playlist.is_file():
                    continue
                album = self._album_for_playlist(playlist)
                if album is not None:
                    albums[album.album_id] = album
        # ライブラリ外のプレイリスト (config 指定・現在の曲・既定) も落とさない
        for playlist in (self.cfg.music_playlist, self._playlist, self._default_playlist):
            if not playlist:
                continue
            album = self._album_for_playlist(playlist)
            if album is not None and album.album_id not in albums:
                albums[album.album_id] = album
        return sorted(albums.values(), key=lambda a: (a.title.lower(), a.album_id))

    def _album_id_for_playlist_locked(self, playlist: str) -> str | None:
        if not playlist:
            return None
        target = Path(playlist).expanduser()
        for album in self._albums_locked():
            try:
                if album.playlist.resolve() == target.resolve():
                    return album.album_id
            except OSError:
                if str(album.playlist) == str(target):
                    return album.album_id
        return target.parent.name or None

    def library(self) -> dict:
        with self._lock:
            albums = []
            for album in self._albums_locked():
                albums.append({
                    "id": album.album_id,
                    "title": album.title,
                    "artist": album.artist,
                    "tracks": [
                        {
                            "index": index,
                            "title": track.title,
                            "duration_sec": track.duration_sec,
                            "file_name": track.path.name,
                        }
                        for index, track in enumerate(album.tracks)
                    ],
                })
            return {"albums": albums, "status": self.status_locked()}

    def _ensure_tracks_locked(self) -> bool:
        if self._tracks and self._tracks_playlist == self._playlist:
            return True
        try:
            self._tracks = parse_playlist(self._playlist)
        except OSError as e:
            log.warning("音楽プレイリストを読めませんでした (%s): %s", self._playlist, e)
            self._tracks = []
            self._tracks_playlist = None
            return False
        if not self._tracks:
            log.warning("音楽プレイリストが空です: %s", self._playlist)
            self._tracks_playlist = None
            return False
        self._tracks_playlist = self._playlist
        self._index %= len(self._tracks)
        return True

    def _current_position_locked(self) -> float:
        if self._proc is not None and self._started_at is not None:
            return self._position + max(0.0, self._clock() - self._started_at)
        return self._position

    def status_locked(self) -> dict:
        track = None
        track_title = None
        duration = None
        if self._tracks and 0 <= self._index < len(self._tracks):
            current = self._tracks[self._index]
            track = current.path.name
            track_title = current.title
            duration = current.duration_sec
        return {
            "enabled": self.enabled,
            "playing": self._proc is not None,
            "album_id": self._album_id_for_playlist_locked(self._playlist),
            "default_album_id": self._album_id_for_playlist_locked(self._default_playlist),
            "track": track,
            "track_title": track_title,
            "duration_sec": duration,
            "index": self._index,
            "tracks": len(self._tracks),
            "position_sec": round(self._current_position_locked(), 1),
            "manual_stop": self._manual_stop,
            "home": self._home,
            "volume_percent": self._volume_percent,
            "autoplay_enabled": self._autoplay_enabled,
            "mono_enabled": self._mono_enabled,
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
        """音量をなめらかに変える。新しい操作が来たらやめる。"""
        fade_sec = self.cfg.music_fade_sec
        self._fade_generation += 1
        generation = self._fade_generation
        if fade_sec <= 0 or start == end:
            self._set_volume(end)
            return
        self._set_volume(start)

        def worker() -> None:
            for i in range(1, FADE_STEPS + 1):
                self._sleep(fade_sec / FADE_STEPS)
                with self._lock:
                    if generation != self._fade_generation:
                        return
                self._set_volume(round(start + (end - start) * i / FADE_STEPS))

        threading.Thread(target=worker, name="music-fade", daemon=True).start()

    # ---------------------------------------------------------------- 再生の核

    def _start_locked(self, fade_in: bool = True) -> bool:
        if not self.enabled or not self._ensure_tracks_locked():
            return False
        if self._proc is not None:
            return True
        track = self._tracks[self._index].path
        if not track.exists():
            log.warning("音楽ファイルがありません: %s", track.name)
            return False
        self._generation += 1
        generation = self._generation
        cmd = ["mpg123", "-q"]
        if self._mono_enabled:
            cmd.append("-m")  # 左右チャンネルを混ぜる (モノラル)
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
            self._fade_locked(0, self._volume_percent)
        else:
            self._fade_generation += 1
            self._set_volume(self._volume_percent)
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
        self._fade_generation += 1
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

    def _switch_playlist_locked(self, playlist: str, *, restore_position: bool = True) -> bool:
        if playlist == self._playlist:
            return self._ensure_tracks_locked()
        self._remember_position_locked()
        was_playing = self._proc is not None
        self._stop_proc_locked(save_position=False)
        self._playlist = playlist
        self._tracks = []
        self._tracks_playlist = None
        saved = self._positions.get(playlist, {}) if restore_position else {}
        self._index = int(saved.get("index", 0)) if isinstance(saved, dict) else 0
        self._position = float(saved.get("position_sec", 0.0)) if isinstance(saved, dict) else 0.0
        ok = self._ensure_tracks_locked()
        if ok and was_playing:
            ok = self._start_locked(fade_in=False)
        return ok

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

    def previous(self) -> bool:
        with self._lock:
            if not self._ensure_tracks_locked():
                return False
            was_playing = self._proc is not None
            # 3秒以上進んでいたら、まず今の曲の頭に戻る (一般的な音楽アプリの挙動)
            restart_current = self._current_position_locked() > 3.0
            self._stop_proc_locked(save_position=False)
            if not restart_current:
                self._index = (self._index - 1) % len(self._tracks)
            self._position = 0.0
            self._manual_stop = False
            ok = self._start_locked(fade_in=False) if was_playing else True
            self._save_state_locked()
            return ok

    def select_track(self, index: int, *, play: bool = True) -> bool:
        with self._lock:
            if not self._ensure_tracks_locked():
                return False
            if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(self._tracks):
                raise ValueError("曲番号が範囲外です")
            was_playing = self._proc is not None
            self._stop_proc_locked(save_position=False)
            self._index = index
            self._position = 0.0
            self._manual_stop = False
            ok = self._start_locked(fade_in=False) if (play or was_playing) else True
            self._save_state_locked()
            return ok

    def select_album(self, album_id: str, *, play: bool = True) -> bool:
        with self._lock:
            album = next((a for a in self._albums_locked() if a.album_id == album_id), None)
            if album is None:
                raise ValueError("そのアルバムはありません")
            was_playing = self._proc is not None
            self._manual_stop = False
            ok = self._switch_playlist_locked(str(album.playlist))
            if ok and (play or was_playing) and self._proc is None:
                ok = self._start_locked(fade_in=False)
            self._save_state_locked()
            return ok

    def set_default_album(self, album_id: str) -> bool:
        with self._lock:
            album = next((a for a in self._albums_locked() if a.album_id == album_id), None)
            if album is None:
                raise ValueError("そのアルバムはありません")
            self._default_playlist = str(album.playlist)
            self._save_state_locked()
            log.info("帰宅時の既定アルバムを変えました: %s", album.title)
            return True

    def set_volume(self, percent: int) -> bool:
        with self._lock:
            if not isinstance(percent, int) or isinstance(percent, bool) or not 0 <= percent <= 100:
                raise ValueError("音量は0〜100の整数にしてください")
            self._volume_percent = percent
            if self._proc is not None:
                self._fade_generation += 1
                self._set_volume(percent)
            self._save_state_locked()
            return True

    def set_autoplay_enabled(self, enabled: bool) -> bool:
        with self._lock:
            if not isinstance(enabled, bool):
                raise ValueError("autoplay_enabled は true か false にしてください")
            self._autoplay_enabled = enabled
            self._save_state_locked()
            log.info("帰宅時の音楽自動再生: %s", "オン" if enabled else "オフ")
            return True

    def set_mono_enabled(self, enabled: bool) -> bool:
        with self._lock:
            if not isinstance(enabled, bool):
                raise ValueError("mono_enabled は true か false にしてください")
            if enabled == self._mono_enabled:
                self._save_state_locked()
                return True
            self._mono_enabled = enabled
            was_playing = self._proc is not None
            ok = True
            if was_playing:
                # mpg123 の -m は起動時だけ効くので、位置を保って起動し直す
                self._stop_proc_locked()
                ok = self._start_locked(fade_in=False)
            self._save_state_locked()
            log.info("音楽のモノラル再生: %s", "オン" if enabled else "オフ")
            return ok

    def command(self, action: str, params: dict | None = None) -> dict:
        """音楽管理 API 用。操作後の状態を返す。入力が不正なら ValueError。"""
        params = params or {}
        if not isinstance(params, dict):
            raise ValueError("params はオブジェクトにしてください")
        with self._lock:
            if action == "play":
                ok = self.play()
            elif action == "pause":
                self.pause()
                ok = True
            elif action == "stop":
                self.stop()
                ok = True
            elif action == "next":
                ok = self.next()
            elif action == "previous":
                ok = self.previous()
            elif action == "select_track":
                ok = self.select_track(params.get("index"), play=params.get("play", True) is not False)
            elif action == "select_album":
                album_id = params.get("album_id")
                if not isinstance(album_id, str):
                    raise ValueError("album_id が必要です")
                ok = self.select_album(album_id, play=params.get("play", True) is not False)
            elif action == "set_default_album":
                album_id = params.get("album_id")
                if not isinstance(album_id, str):
                    raise ValueError("album_id が必要です")
                ok = self.set_default_album(album_id)
            elif action == "set_volume":
                ok = self.set_volume(params.get("volume_percent"))
            elif action == "set_autoplay":
                ok = self.set_autoplay_enabled(params.get("autoplay_enabled"))
            elif action == "set_mono":
                ok = self.set_mono_enabled(params.get("mono_enabled"))
            else:
                raise ValueError("知らない音楽の操作です")
            status = self.status_locked()
            status["ok"] = bool(ok)
            return status

    def start_auto(self) -> bool:
        """帰宅時の自動開始。既定アルバムへ切り替え、手動停止ラッチは帰宅を境に解除する。"""
        with self._lock:
            self._home = True
            self._manual_stop = False
            if not self._autoplay_enabled:
                self._save_state_locked()
                log.info("帰宅しましたが、音楽の自動再生はオフです")
                return False
            if self._default_playlist and self._default_playlist != self._playlist:
                self._switch_playlist_locked(self._default_playlist)
            ok = self._start_locked()
            self._save_state_locked()
            return ok

    def stop_auto(self) -> None:
        """不在判定での停止。位置は保存し、次の帰宅で続きから流す。"""
        with self._lock:
            self._home = False
            if self._proc is not None:
                # 不在なので聞く人はいない。フェードは短く済ませて確実に止める
                self._fade_locked(self._volume_percent, 0)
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

    # ---------------------------------------------------------------- ペアリング

    def _auth_path(self) -> Path | None:
        return Path(self.cfg.music_auth_file) if self.cfg.music_auth_file else None

    def _load_auth(self) -> dict:
        path = self._auth_path()
        if path is None:
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_auth(self, data: dict) -> None:
        path = self._auth_path()
        if path is None:
            raise RuntimeError("music_auth_file が設定されていません")
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="music-auth-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def create_pairing_code(self) -> str:
        """スペース初回接続用の8桁コードを作る。コード自体は保存せず、ハッシュだけ残す。"""
        with self._lock:
            code = f"{secrets.randbelow(100_000_000):08d}"
            data = self._load_auth()
            data["pairing"] = {
                "code_hash": _sha256(code),
                "expires_at": time.time() + PAIRING_CODE_TTL_SEC,
            }
            self._pairing_failures = 0
            self._save_auth(data)
            return code

    def pair(self, code: object) -> str | None:
        """ペアリングコードが正しければ、スペース保存用のトークンを1回だけ返す。"""
        with self._lock:
            if not isinstance(code, str) or not code.isdigit() or len(code) != 8:
                return None
            data = self._load_auth()
            pairing = data.get("pairing")
            if not isinstance(pairing, dict):
                return None
            if float(pairing.get("expires_at", 0)) < time.time():
                data.pop("pairing", None)
                self._save_auth(data)
                return None
            if not hmac.compare_digest(_sha256(code), str(pairing.get("code_hash", ""))):
                self._pairing_failures += 1
                if self._pairing_failures >= PAIRING_MAX_FAILURES:
                    data.pop("pairing", None)
                    self._save_auth(data)
                return None
            token = secrets.token_urlsafe(32)
            tokens = data.get("tokens")
            if not isinstance(tokens, list):
                tokens = []
            tokens.append({"token_hash": _sha256(token), "created_at": time.time()})
            data["tokens"] = tokens[-10:]
            data.pop("pairing", None)
            self._pairing_failures = 0
            self._save_auth(data)
            log.info("音楽管理スペースをペアリングしました")
            return token

    def verify_token(self, token: object) -> bool:
        if not isinstance(token, str) or not token:
            return False
        digest = _sha256(token)
        tokens = self._load_auth().get("tokens")
        if not isinstance(tokens, list):
            return False
        return any(
            isinstance(item, dict)
            and hmac.compare_digest(digest, str(item.get("token_hash", "")))
            for item in tokens
        )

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
        actions = {
            "play": self.play,
            "pause": self.pause,
            "stop": self.stop,
            "next": self.next,
            "previous": self.previous,
            "mono": lambda: self.set_mono_enabled(True),
            "stereo": lambda: self.set_mono_enabled(False),
        }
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


def create_pairing_code(cfg: Config) -> str:
    """常駐サービスとは別プロセスで、ペアリングコードだけを作る。"""
    player = object.__new__(MusicPlayer)
    player.cfg = cfg
    player._lock = threading.RLock()
    player._pairing_failures = 0
    return player.create_pairing_code()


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
