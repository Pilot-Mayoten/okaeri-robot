"""使い方:
  python3 -m okaeri                 常駐して監視する (systemd から起動する形)
  python3 -m okaeri --probe         今の iPhone の見え方を1回だけ確認する
                                    終了コード: 0=PRESENT 1=ABSENT 2=UNKNOWN(ネットワーク断) 3=設定エラー
  python3 -m okaeri --test-sound    挨拶を1回だけ再生する
  python3 -m okaeri --report        iPhone が見えなかった時間を、ログから集計する
  python3 -m okaeri --report --hours 2   ... 直近2時間だけ集計する
"""

from __future__ import annotations

import argparse
import shutil
import sys
from datetime import datetime, timedelta

from . import __version__
from .app import run, setup_logging
from .config import ConfigError, load_config
from .detector import Observation, PingDetector
from .report import parse, parse_transitions, read_log_lines, render, since
from .speaker import Speaker


def _probe(cfg) -> int:
    det = PingDetector(
        cfg.phone_ip,
        cfg.network_check_host,
        attempts=cfg.ping_attempts,
        timeout_sec=cfg.ping_timeout_sec,
    )
    host = det.check_host()
    print(f"iPhone の IP:           {cfg.phone_ip}")
    print(f"ネットワーク確認の相手: {host or '(取得できません)'}")
    obs = det.observe()
    if obs is Observation.UNKNOWN:
        print("ネットワーク:           DOWN (相手に届きません。Wi-Fi 接続を確認してください)")
    else:
        print("ネットワーク:           UP")
    print(f"判定:                   {obs.value}")
    if obs is Observation.ABSENT:
        print("  iPhone が同じ Wi-Fi にいて画面を点けているのに ABSENT なら、")
        print("  phone_ip が違うか、iPhone の IP が変わっています (iPhone の Wi-Fi 詳細で確認)。")
    return {Observation.PRESENT: 0, Observation.ABSENT: 1, Observation.UNKNOWN: 2}[obs]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="okaeri", description="おかえりロボ")
    ap.add_argument("--config", help="設定ファイルのパス (省略時はリポジトリ直下の config.toml)")
    ap.add_argument("--probe", action="store_true", help="iPhone の見え方を1回確認して終了")
    ap.add_argument("--test-sound", action="store_true", help="挨拶を1回再生して終了")
    ap.add_argument("--report", action="store_true", help="ログから、iPhone が見えなかった時間を集計して終了")
    ap.add_argument("--hours", type=float, help="--report で、直近の何時間だけを集計するか (例: 2)")
    ap.add_argument("-v", "--verbose", action="store_true", help="詳細ログ")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"設定エラー: {e}", file=sys.stderr)
        return 3

    if args.report:
        if not cfg.log_file:
            print("log_file が空なので、集計できません。config.toml で log_file を設定してください", file=sys.stderr)
            return 3
        lines = read_log_lines(cfg.log_file)
        events, transitions = parse(lines), parse_transitions(lines)
        now = datetime.now()
        if args.hours:
            start = now - timedelta(hours=args.hours)
            events, transitions = since(events, start), since(transitions, start)
        print(render(events, now, cfg.away_threshold_sec, transitions=transitions,
                     window_hours=args.hours))
        return 0

    if shutil.which("ping") is None:
        print("ping コマンドがありません: sudo apt install iputils-ping", file=sys.stderr)
        return 3

    if args.probe:
        return _probe(cfg)
    if args.test_sound:
        setup_logging(cfg, args.verbose)
        return 0 if Speaker(cfg).say() else 1
    return run(cfg, args.verbose)


if __name__ == "__main__":
    sys.exit(main())
