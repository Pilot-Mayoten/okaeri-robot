"""実プロセスを、偽の ping / mpg123 / amixer を PATH に置いて動かす (約 30 秒)。

PC 上で subprocess・設定読み込み・ログ・シグナル処理まで一通り通すためのもの。
iPhone の「在/不在」とルーターの「生/死」は状態ファイルで切り替える。
"""

import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PING = """#!/bin/sh
# 最後の引数が宛先。phone.up / gw.up ファイルの有無で応答を決める
for a; do ip="$a"; done
case "$ip" in
  192.168.1.50) [ -e "$FAKE_DIR/phone.up" ] && exit 0 || exit 1 ;;
  192.168.1.1)  [ -e "$FAKE_DIR/gw.up" ] && exit 0 || exit 1 ;;
esac
exit 2
"""
LOGGER = """#!/bin/sh
echo "$(basename "$0") $*" >> "$FAKE_DIR/calls.log"
exit 0
"""


class E2E(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        bindir = self.d / "bin"
        bindir.mkdir()
        for name, body in (("ping", PING), ("mpg123", LOGGER), ("amixer", LOGGER)):
            p = bindir / name
            p.write_text(body)
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
        (self.d / "okaeri.mp3").write_bytes(b"dummy")
        self.log = self.d / "okaeri.log"
        (self.d / "config.ini").write_text(f"""[phone]
ip = 192.168.1.50
[detection]
poll_interval_sec = 1
away_threshold_sec = 5
arrive_confirm_count = 2
ping_count = 1
ping_timeout_sec = 1
gateway_ip = 192.168.1.1
startup_grace_sec = 0
[logging]
file = {self.log}
heartbeat_interval_sec = 0
""", encoding="utf-8")
        self.set_phone(True)
        self.set_gw(True)
        env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", FAKE_DIR=str(self.d),
                   PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "okaeri", "--config", str(self.d / "config.ini")],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def tearDown(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.proc.stdout.close()

    def set_phone(self, up):
        f = self.d / "phone.up"
        f.touch() if up else f.unlink(missing_ok=True)

    def set_gw(self, up):
        f = self.d / "gw.up"
        f.touch() if up else f.unlink(missing_ok=True)

    def plays(self):
        f = self.d / "calls.log"
        if not f.exists():
            return 0
        return sum(1 for ln in f.read_text().splitlines() if ln.startswith("mpg123 "))

    def test_scenarios(self):
        # 1) 在宅中は喋らない
        time.sleep(3)
        self.assertEqual(self.plays(), 0)

        # 2) ルーター停止 + iPhone 不可視 (ルーター再起動): 長くても喋らない・不在にもならない
        self.set_phone(False)
        self.set_gw(False)
        time.sleep(8)
        self.set_gw(True)   # ルーター復旧、iPhone はまだ戻らない (3秒 < 閾値 5秒)
        time.sleep(3)
        self.set_phone(True)
        time.sleep(4)
        self.assertEqual(self.plays(), 0)

        # 3) 閾値未満の外出 (3秒) は喋らない
        self.set_phone(False)
        time.sleep(3)
        self.set_phone(True)
        time.sleep(4)
        self.assertEqual(self.plays(), 0)

        # 4) 閾値超えの外出 -> 帰宅で 1 回だけ喋る
        self.set_phone(False)
        time.sleep(9)
        self.assertEqual(self.plays(), 0)
        self.set_phone(True)
        time.sleep(6)
        self.assertEqual(self.plays(), 1)
        calls = (self.d / "calls.log").read_text().splitlines()
        self.assertTrue(calls[0].startswith("amixer -M -q -c Headphones sset Headphones 50%"), calls)
        self.assertIn("mpg123 -q -a plughw:CARD=Headphones,DEV=0", calls[1])

        # 5) その後ずっと在宅でも追加では喋らない
        time.sleep(5)
        self.assertEqual(self.plays(), 1)

        # 6) SIGTERM で正常終了する (systemd stop)
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(timeout=10), 0)

        log = self.log.read_text(encoding="utf-8")
        for needle in ("ネットワーク断", "HOME -> AWAY", "帰宅を検知", "発声 完了"):
            self.assertIn(needle, log)
        self.assertEqual(log.count("帰宅を検知"), 1)
        self.assertEqual(log.count("HOME -> AWAY"), 1)  # 手順2・3 では AWAY にならない
        self.assertRegex(log, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ")

    def test_config_error_exits_78(self):
        bad = self.d / "bad.ini"
        bad.write_text("[phone]\nip =\n")
        r = subprocess.run([sys.executable, "-m", "okaeri", "--config", str(bad)], cwd=ROOT,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 78)
        self.assertIn("設定エラー", r.stderr)


if __name__ == "__main__":
    unittest.main()
