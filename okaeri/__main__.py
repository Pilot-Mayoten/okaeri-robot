"""CLI。  python3 -m okaeri --config config.ini [--check | --probe | --test-speak]"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import signal
import sys
import threading
from typing import List, Optional

from . import __version__
from .app import App, setup_logging
from .audio import Speaker, card_exists
from .config import Config, ConfigError, load
from .probe import Prober
from .proc import run_cmd

EX_CONFIG = 78  # systemd unit の RestartPreventExitStatus と対応 (設定ミスで再起動ループしない)


def check(cfg: Config) -> int:
    """設置時の自己診断。何も再生しない。NG があれば 1 を返す。"""
    ng = 0

    def report(level: str, msg: str) -> None:
        nonlocal ng
        if level == "NG":
            ng += 1
        print(f"[{level:4}] {msg}")

    report("OK", f"設定ファイルを読めました (phone.ip={cfg.phone_ip})")
    for cmd, why in (("ping", "iPhone の観測"), ("mpg123", "mp3 再生"), ("amixer", "音量設定")):
        report("OK" if shutil.which(cmd) else "NG", f"{cmd} ({why})")
    if cfg.audio_file.is_file():
        report("OK", f"音声ファイル {cfg.audio_file}")
    else:
        report("WARN", f"音声ファイルが有りません: {cfg.audio_file} (Open JTalk にフォールバックします)")
        tts_ok = all(shutil.which(c) for c in ("open_jtalk", "aplay"))
        tts_ok = tts_ok and os.path.exists(cfg.openjtalk_dict) and os.path.exists(cfg.openjtalk_voice)
        report("OK" if tts_ok else "NG", "Open JTalk (open_jtalk / aplay / 辞書 / 音声)")

    ce = card_exists(cfg.alsa_device)
    if ce is None:
        report("WARN", f"alsa_device={cfg.alsa_device}: カードの存在を確認できません (PC 上なら正常)")
    else:
        report("OK" if ce else "NG", f"ALSA カード (alsa_device={cfg.alsa_device})")
    if shutil.which("amixer"):
        r = run_cmd(["amixer", "-c", cfg.mixer_card, "sget", cfg.mixer_control], 10)
        report("OK" if r.rc == 0 else "NG", f"ミキサー (card={cfg.mixer_card} control={cfg.mixer_control})")

    prober = Prober(cfg)
    try:
        gw = prober.gateway()
    except FileNotFoundError:
        gw = None
    report("OK" if gw else "NG", f"ゲートウェイ: {gw or '検出できません (ネットワーク未接続?)'}")
    return 1 if ng else 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="okaeri", description="おかえりロボ v1")
    ap.add_argument("--config", default="config.ini", help="設定ファイル (既定: ./config.ini)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="設置の自己診断 (何も再生しない)")
    mode.add_argument("--probe", action="store_true", help="今の観測結果を 1 回表示して終了")
    mode.add_argument("--test-speak", action="store_true", help="挨拶を 1 回再生して終了 (音量調整用)")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    try:
        cfg = load(args.config)
    except ConfigError as e:
        print(f"設定エラー: {e}", file=sys.stderr)
        return EX_CONFIG

    if args.check:
        return check(cfg)

    if args.probe:
        try:
            print(Prober(cfg).observe().value)
        except FileNotFoundError as e:
            print(f"コマンドがありません: {e}", file=sys.stderr)
            return 1
        return 0
    if args.test_speak:
        setup_logging(cfg)
        return 0 if Speaker(cfg).speak() else 1

    setup_logging(cfg)
    if not shutil.which("ping"):
        logging.getLogger("okaeri").error("ping コマンドがありません (iputils-ping をインストールしてください)")
        return EX_CONFIG

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    App(cfg, Prober(cfg).observe, Speaker(cfg).speak).run(stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())
