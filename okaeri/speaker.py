"""音声の再生。

第一候補は音声ファイル (okaeri.mp3 / okaeri.wav)。無ければ Open JTalk で読み上げる。
出力先は Pi の 3.5mm ジャック (ALSA の Headphones) に固定する。
"""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from .config import Config

log = logging.getLogger("okaeri")

PLAY_TIMEOUT_SEC = 60


class Speaker:
    def __init__(self, cfg: Config, run: Callable[..., subprocess.CompletedProcess] = subprocess.run):
        self.cfg = cfg
        self._run = run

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
        """挨拶を再生する。成功したら True。"""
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
