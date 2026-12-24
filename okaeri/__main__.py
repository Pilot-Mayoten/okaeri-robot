"""使い方:
  python3 -m okaeri                 常駐して監視する (systemd から起動する形)
  python3 -m okaeri --probe         今の iPhone の見え方を1回だけ確認する
                                    終了コード: 0=PRESENT 1=ABSENT 2=UNKNOWN(ネットワーク断) 3=設定エラー
  python3 -m okaeri --test-sound    挨拶を1回だけ再生する
  python3 -m okaeri --report        iPhone が見えなかった時間を、ログから集計する
  python3 -m okaeri --report --hours 2   ... 直近2時間だけ集計する (朝ブリーフの結果も出る)
  python3 -m okaeri --gen-token     朝ブリーフの認証トークンを1つ作って表示する
  python3 -m okaeri --music play|pause|stop|next|previous|mono|stereo|status
                                    音楽を操作する (v1.4。常駐サービスへ指示を送る)
  python3 -m okaeri --music-pair-code
                                    音楽管理スペース初回接続用の8桁コードを作る (10分有効)
  python3 -m okaeri --send-test-brief okaeri.mp3
                                    朝ブリーフの受け口に、テスト音声を送る (Muse の代わり)
"""

from __future__ import annotations

import argparse
import json
import secrets
import shutil
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from . import __version__
from .app import run, setup_logging
from .config import ConfigError, load_config
from .detector import Observation, PingDetector
from .phone_ip import resolve_phone_ip
from .report import parse, parse_briefs, parse_transitions, read_log_lines, render, since
from .speaker import Speaker


def _probe(cfg) -> int:
    phone_ip, source = resolve_phone_ip(cfg)
    det = PingDetector(
        phone_ip,
        cfg.network_check_host,
        attempts=cfg.ping_attempts,
        timeout_sec=cfg.ping_timeout_sec,
    )
    host = det.check_host()
    note = "  (iPhone からの通知で直した値)" if source == "learned" else ""
    print(f"iPhone の IP:           {phone_ip}{note}")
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


def _send_test_brief(cfg, audio_path: str, url: str | None, date: str | None, expires_in: float) -> int:
    """Muse の代わりに、朝ブリーフの受け口へ音声を送る。トークンは config.toml から読む
    (コマンドラインに書くと、履歴に残るため)。"""
    if not cfg.brief_token:
        print("brief_token が config.toml にありません。--gen-token で作って書いてください", file=sys.stderr)
        return 3
    try:
        data = Path(audio_path).read_bytes()
    except OSError as e:
        print(f"音声ファイルを読めません: {e}", file=sys.stderr)
        return 3
    date = date or datetime.now().strftime("%Y-%m-%d")
    expires = (datetime.now().astimezone() + timedelta(seconds=expires_in)).isoformat(timespec="seconds")
    base = (url or f"http://127.0.0.1:{cfg.brief_port}").rstrip("/")
    req = urllib.request.Request(
        base + "/okaeri/v1/brief",
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {cfg.brief_token}",
            "Content-Type": "audio/mpeg",
            "X-Brief-Date": date,
            "X-Brief-Expires-At": expires,
        },
    )
    # 環境変数のプロキシ設定は使わない (Pi 自身や tailnet 宛てなので)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    print(f"送り先: {base}/okaeri/v1/brief")
    print(f"日付: {date}  有効期限: {expires}  音声: {len(data)} バイト")
    try:
        with opener.open(req, timeout=60) as resp:
            status, body = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        print(f"送れませんでした: {e}", file=sys.stderr)
        return 2
    print(f"HTTP {status}")
    try:
        print(json.dumps(json.loads(body), ensure_ascii=False, indent=2))
    except ValueError:
        print(body.decode("utf-8", "replace"))
    return 0 if 200 <= status < 300 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="okaeri", description="おかえりロボ")
    ap.add_argument("--config", help="設定ファイルのパス (省略時はリポジトリ直下の config.toml)")
    ap.add_argument("--probe", action="store_true", help="iPhone の見え方を1回確認して終了")
    ap.add_argument("--test-sound", action="store_true", help="挨拶を1回再生して終了")
    ap.add_argument("--report", action="store_true", help="ログから、iPhone が見えなかった時間を集計して終了")
    ap.add_argument("--hours", type=float, help="--report で、直近の何時間だけを集計するか (例: 2)")
    ap.add_argument("--gen-token", action="store_true", help="朝ブリーフの認証トークンを作って表示して終了")
    ap.add_argument("--send-test-brief", metavar="MP3", help="朝ブリーフの受け口にテスト音声 (mp3) を送って終了")
    ap.add_argument("--music", choices=["play", "pause", "stop", "next", "previous", "mono", "stereo", "status"],
                    help="音楽を操作して終了 (v1.4。常駐サービスが実行する)")
    ap.add_argument("--music-pair-code", action="store_true",
                    help="音楽管理スペース初回接続用の8桁コードを作って表示して終了 (10分有効)")
    ap.add_argument("--brief-url", help="--send-test-brief の送り先 (省略時は、この Pi の受け口 http://127.0.0.1:ポート)")
    ap.add_argument("--brief-date", help="--send-test-brief の日付 YYYY-MM-DD (省略時は今日。"
                                         "テストでは、本物と区別できる日付を使う)")
    ap.add_argument("--brief-expires-in", type=float, default=600,
                    help="--send-test-brief の有効期限を、今から何秒後にするか (初期値 600。負の値で期限切れの試験)")
    ap.add_argument("-v", "--verbose", action="store_true", help="詳細ログ")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    if args.gen_token:  # 設定ファイルは要らない
        print(secrets.token_urlsafe(32))
        print("↑ これを config.toml の brief_token に書いてください (chmod 600 config.toml も)。", file=sys.stderr)
        print("  Muse にも渡しますが、チャットやリポジトリには書かないでください。", file=sys.stderr)
        return 0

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
        events, transitions, briefs = parse(lines), parse_transitions(lines), parse_briefs(lines)
        if not cfg.brief_enabled and not briefs:
            briefs = None  # 朝ブリーフを使っていなければ、その欄は出さない
        now = datetime.now()
        if args.hours:
            start = now - timedelta(hours=args.hours)
            events, transitions = since(events, start), since(transitions, start)
            if briefs is not None:
                briefs = since(briefs, start)
        print(render(events, now, cfg.away_threshold_sec, transitions=transitions,
                     window_hours=args.hours, briefs=briefs))
        return 0

    if args.music:  # 制御ファイルを書くだけなので、ping は要らない
        from .music import send_command

        try:
            status = send_command(cfg, args.music)
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            return 3
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0

    if args.music_pair_code:
        from .music import create_pairing_code

        try:
            code = create_pairing_code(cfg)
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            return 3
        print(code)
        print("↑ 音楽管理スペースに入力してください (10分有効)。", file=sys.stderr)
        return 0

    if args.send_test_brief:  # 送るだけなので、ping は要らない
        return _send_test_brief(cfg, args.send_test_brief, args.brief_url, args.brief_date, args.brief_expires_in)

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
