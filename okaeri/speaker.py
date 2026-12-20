"""音声の再生。

第一候補は音声ファイル (okaeri.mp3 / okaeri.wav)。無ければ Open JTalk で読み上げる。
出力先は Pi の 3.5mm ジャック (ALSA の Headphones) に固定する。

帰宅の挨拶と朝ブリーフが重ならないよう、発声は SpeechGate で直列化する。
"""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

try:
    import fcntl  # Linux (Pi) のみ。無い環境では、プロセス内の直列化だけにする
except ImportError:  # pragma: no cover
    fcntl = None

from .config import Config

log = logging.getLogger("okaeri")

PLAY_TIMEOUT_SEC = 60


class SpeechGate:
    """発声の直列化。`with gate:` の中でだけ、スピーカーとミキサー (音量) を使う。

    - 同時に発声できるのは1つだけ。ほかは、終わるまで待つ (捨てない)
    - 発声が終わってから gap_sec 秒は、次の発声を始めない (「再生直後」に重ならない)
    - lock_file があれば、ファイルロックで別プロセス (`--test-sound` など) とも直列化する
    """

    def __init__(
        self,
        gap_sec: float = 1.0,
        lock_file: str = "",
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.gap_sec = gap_sec
        self._clock = clock
        self._sleep = sleep
        self._thread_lock = threading.Lock()
        self._last_end: float | None = None
        self._fd: int | None = None
        if lock_file and fcntl is not None:
            try:
                self._fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
            except OSError as e:
                log.warning("発声のロックファイルを開けません (このプロセス内だけで直列化します): %s", e)

    def _file_last_end(self) -> float | None:
        try:
            return float(os.pread(self._fd, 64, 0).decode("ascii").strip())
        except (OSError, ValueError):
            return None

    def __enter__(self) -> "SpeechGate":
        if not self._thread_lock.acquire(blocking=False):
            log.info("別の発声が終わるのを待ちます")
            self._thread_lock.acquire()
        try:
            if self._fd is not None:
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    log.info("別のプロセスの発声が終わるのを待ちます")
                    fcntl.flock(self._fd, fcntl.LOCK_EX)
            last = self._file_last_end() if self._fd is not None else self._last_end
            if last is not None:
                wait = self.gap_sec - (self._clock() - last)
                if 0 < wait <= max(self.gap_sec, 0):
                    self._sleep(wait)
        except BaseException:
            self._release()
            raise
        return self

    def _release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            except OSError:
                pass
        self._thread_lock.release()

    def __exit__(self, *exc) -> bool:
        now = self._clock()
        self._last_end = now
        if self._fd is not None:
            try:
                os.ftruncate(self._fd, 0)
                os.pwrite(self._fd, f"{now:.3f}".encode("ascii"), 0)
            except OSError:
                pass
        self._release()
        return False


class Speaker:
    def __init__(
        self,
        cfg: Config,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        gate: SpeechGate | None = None,
        music=None,
    ):
        self.cfg = cfg
        self._run = run
        self.gate = gate or SpeechGate(cfg.speech_gap_sec, cfg.speech_lock_file)
        self.music = music  # 音楽再生中なら、挨拶の間だけ止めて再開する (v1.4)

    # --- 音量 ---
    def set_volume(self) -> None:
        cfg = self.cfg
        try:
            self._run(
                ["amixer", "-q", "-c", cfg.mixer_card, "sset", cfg.mixer_control, f"{cfg.volume_percent}%"],
                check=True,
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("音量を設定できませんでした (そのまま再生します): %s", e)

    # --- 再生 ---
    def _find_audio(self) -> str | None:
        """設定の音声ファイルを探す。無ければ、拡張子だけ違うもの (.mp3 / .wav) を探す。

        okaeri.mp3 の設定のまま okaeri.wav を置いても、設定を書き換えずに使える。
        """
        audio = self.cfg.audio_file
        if not audio:
            return None
        path = Path(audio)
        if path.exists():
            return str(path)
        for ext in (".mp3", ".wav"):
            alt = path.with_suffix(ext)
            if alt != path and alt.exists():
                log.info("%s がないので、%s を使います", path.name, alt.name)
                return str(alt)
        return None

    def _play_file(self, path: str) -> bool:
        """音声ファイルを再生する。.wav は aplay、それ以外 (.mp3 等) は mpg123 で。"""
        device = self.cfg.audio_device
        if Path(path).suffix.lower() == ".wav":
            cmd = ["aplay", "-q"] + (["-D", device] if device else [])
        else:
            cmd = ["mpg123", "-q"] + (["-a", device] if device else [])
        return self._try(cmd + [path])

    def _play_tts(self, text: str) -> bool:
        cfg = self.cfg
        if not (Path(cfg.open_jtalk_dict).exists() and Path(cfg.open_jtalk_voice).exists()):
            log.warning("Open JTalk の辞書または音声が見つかりません")
            return False
        fd, wav = tempfile.mkstemp(suffix=".wav", prefix="okaeri-")
        os.close(fd)
        try:
            synth = self._try(
                ["open_jtalk", "-x", cfg.open_jtalk_dict, "-m", cfg.open_jtalk_voice, "-ow", wav],
                input=text.encode("utf-8"),
            )
            if not synth:
                return False
            cmd = ["aplay", "-q"]
            if cfg.audio_device:
                cmd += ["-D", cfg.audio_device]
            cmd.append(wav)
            return self._try(cmd)
        finally:
            try:
                os.unlink(wav)
            except OSError:
                pass

    def _try(self, cmd: list[str], input: bytes | None = None) -> bool:
        try:
            self._run(
                cmd,
                check=True,
                input=input,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=PLAY_TIMEOUT_SEC,
            )
            return True
        except FileNotFoundError:
            log.warning("コマンドが見つかりません: %s", cmd[0])
        except subprocess.CalledProcessError as e:
            detail = (e.stderr or b"").decode("utf-8", "replace").strip()
            log.warning("%s が失敗しました (終了コード %s): %s", cmd[0], e.returncode, detail)
        except subprocess.TimeoutExpired:
            log.warning("%s が %s 秒で終わりませんでした", cmd[0], PLAY_TIMEOUT_SEC)
        return False

    def say(self) -> bool:
        """挨拶を再生する。成功したら True。ほかの発声 (朝ブリーフ等) の最中なら、終わるまで待つ。"""
        with self.gate:
            if self.music is not None:
                with self.music.suspended_for_speech():
                    return self._say()
            return self._say()

    def _say(self) -> bool:
        self.set_volume()
        audio = self._find_audio()
        if audio:
            if self._play_file(audio):
                return True
            log.warning("音声ファイルを再生できなかったので、読み上げに切り替えます")
        else:
            log.info("音声ファイルがないので、読み上げで代用します: %s", self.cfg.audio_file)
        if self._play_tts(self.cfg.greeting_text):
            return True
        log.error("音声を出せませんでした。okaeri.mp3 を置くか、mpg123 / open-jtalk を確認してください")
        return False
