"""音声再生。出力先は 3.5mm ジャック (ALSA デバイス) に固定する。

  1. audio_file (okaeri.mp3) があれば mpg123 で再生する
  2. 無ければ Open JTalk で合成して aplay で再生する (ファイルがある場合はここに落ちない)

設計上の約束:
  * 出力先 ALSA デバイスを必ず明示する。デフォルト出力 (HDMI 等) には絶対に流さない。
  * 音量を設定できなかった場合は再生しない (想定外の大音量で喋らない)。
  * 再生の失敗後に再試行・別手段での再生はしない (二重に喋らない)。
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
from pathlib import Path
from typing import List, Optional

from .config import Config
from .proc import Runner, run_cmd

log = logging.getLogger("okaeri.audio")


def _tail(text: str, n: int = 300) -> str:
    text = text.strip()
    return text[-n:] if text else ""


class Speaker:
    def __init__(self, cfg: Config, runner: Runner = run_cmd) -> None:
        self.cfg = cfg
        self.runner = runner

    # --- 公開 ---
    def speak(self) -> bool:
        """挨拶を1回再生する。成功なら True。例外は送出せず、失敗はログに残して False を返す。"""
        try:
            if not self._set_volume():
                return False
            if self.cfg.audio_file.is_file():
                return self._play_file(self.cfg.audio_file)
            log.warning("音声ファイルが無いため Open JTalk で読み上げます: %s", self.cfg.audio_file)
            return self._speak_tts()
        except FileNotFoundError as e:
            log.error("音声再生に必要なコマンドがありません: %s", e)
        except Exception:
            log.exception("音声再生中に予期しないエラー")
        return False

    # --- 内部 ---
    def _set_volume(self) -> bool:
        c = self.cfg
        argv = ["amixer", "-M", "-q", "-c", c.mixer_card, "sset", c.mixer_control, f"{c.volume_percent}%"]
        res = self.runner(argv, 10, None)
        if res.rc != 0:
            log.error("音量を設定できないため再生しません (mixer_card=%s mixer_control=%s): %s",
                      c.mixer_card, c.mixer_control, _tail(res.err))
            return False
        return True

    def _play_file(self, path: Path) -> bool:
        argv = ["mpg123", "-q", "-a", self.cfg.alsa_device, str(path)]
        res = self.runner(argv, self.cfg.play_timeout_sec, None)
        if res.rc != 0:
            log.error("mpg123 が失敗しました (rc=%s): %s", res.rc, _tail(res.err))
            return False
        return True

    def _play_wav(self, path: Path) -> bool:
        argv = ["aplay", "-q", "-D", self.cfg.alsa_device, str(path)]
        res = self.runner(argv, self.cfg.play_timeout_sec, None)
        if res.rc != 0:
            log.error("aplay が失敗しました (rc=%s): %s", res.rc, _tail(res.err))
            return False
        return True

    def _speak_tts(self) -> bool:
        c = self.cfg
        tmpdir = Path(tempfile.mkdtemp(prefix="okaeri-"))
        try:
            wav = tmpdir / "greeting.wav"
            argv: List[str] = ["open_jtalk", "-x", c.openjtalk_dict, "-m", c.openjtalk_voice,
                               "-ow", str(wav)]
            res = self.runner(argv, c.play_timeout_sec, c.greeting_text.encode("utf-8"))
            if res.rc != 0 or not wav.is_file():
                log.error("Open JTalk の合成に失敗しました (rc=%s): %s", res.rc, _tail(res.err))
                return False
            return self._play_wav(wav)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


def card_exists(alsa_device: str, cards_text: Optional[str] = None) -> Optional[bool]:
    """alsa_device の CARD=xxx が /proc/asound/cards に存在するか。判定不能なら None。"""
    m = re.search(r"CARD=([^,:]+)", alsa_device)
    if not m:
        return None
    if cards_text is None:
        try:
            cards_text = Path("/proc/asound/cards").read_text()
        except OSError:
            return None
    return re.search(r"\[\s*" + re.escape(m.group(1)) + r"\s*\]", cards_text) is not None
