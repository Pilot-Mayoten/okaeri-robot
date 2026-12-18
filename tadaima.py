#!/usr/bin/env python3
"""
ただいまロボ v1 - センサーなしで「帰宅だけ」を検知する

仕組み (状態遷移):
  AWAY (不在が続いた) -> スマホが家のWi-Fiに戻った  => 喋る (1回だけ)
  HOME (在宅)         -> スマホがWi-Fiから消え続けた => AWAY になる (喋らない)
  HOME のままスマホが見え続ける                    => 何もしない

これで「家を出る時」には喋らず、「帰ってきた時」だけ喋る。

前提:
  - Raspberry Pi と iPhone が同じ家のWi-Fiにいる
  - ルーターで iPhone に固定IPを割り当てるのがおすすめ (DHCP予約)
  - iPhone側: 設定 > Wi-Fi > 自宅SSID > 「プライベートWi-Fiアドレス」を
    そのSSIDでは固定/オフ寄りにしておくと検知が安定する

音声:
  - 同じフォルダに tadaima.mp3 があればそれを再生する (一番確実)
  - なければ Open JTalk / espeak-ng があれば読み上げる
"""

import os
import subprocess
import time
from datetime import datetime

# ===== 設定 (ここだけ書き換える) =====
PHONE_IP = "192.168.1.50"      # ← iPhoneの自宅での固定IPに書き換える
CHECK_INTERVAL_SEC = 20        # 何秒ごとに確認するか
AWAY_THRESHOLD_SEC = 600       # 10分見えなければ「不在」と判定
ARRIVE_CONFIRM_COUNT = 2       # 帰宅は2回連続で見えたら確定 (誤検知防止)
GREETING_TEXT = "おかえりなさい！"
AUDIO_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "okaeri.mp3")

# 将来拡張フラグ (照明・エアコン) - v1では使わない
ENABLE_IR_CONTROL = False


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def phone_present() -> bool:
    """ping で iPhone が家のネットワークにいるか確認する"""
    result = subprocess.run(
        ["ping", "-c", "1", "-W", "2", PHONE_IP],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def speak(text: str):
    # 1) 音声ファイルがあれば再生 (mpg123 / ffplay / mpv のどれか)
    if os.path.exists(AUDIO_FILE):
        for player in (["mpg123", "-q", AUDIO_FILE],
                       ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", AUDIO_FILE],
                       ["mpv", "--really-quiet", AUDIO_FILE]):
            try:
                subprocess.run(player, check=True)
                return
            except (FileNotFoundError, subprocess.CalledProcessError):
                continue
    # 2) Open JTalk
    try:
        p1 = subprocess.Popen(["echo", text], stdout=subprocess.PIPE)
        p2 = subprocess.Popen(
            ["open_jtalk",
             "-x", "/var/lib/mecab/dic/open-jtalk/naist-jdic",
             "-m", "/usr/share/hts-voice/nitech-jp-atr503-m001/nitech_jp_atr503_m001.htsvoice",
             "-ow", "/tmp/tadaima.wav"],
            stdin=p1.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        p1.stdout.close()
        if p2.wait() == 0:
            subprocess.run(["aplay", "-q", "/tmp/tadaima.wav"])
            return
    except FileNotFoundError:
        pass
    # 3) espeak-ng (最後の手段・機械音声)
    try:
        subprocess.run(["espeak-ng", "-v", "ja", text])
        return
    except FileNotFoundError:
        pass
    log("音声を出せる手段が見つかりませんでした。okaeri.mp3 を置くのが確実です。")


# ===== 将来拡張: ここに照明・エアコン操作を足す =====
def on_arrive_home():
    speak(GREETING_TEXT)
    if ENABLE_IR_CONTROL:
        # TODO(v2): 赤外線LED (GPIO) から学習済みリモコン信号を送る
        # turn_on_light()
        # turn_on_aircon()
        pass


def main():
    log("ただいまロボ v1 起動")
    # 起動時は今の状態をそのまま初期値にする (再起動で誤って喋らないため)
    state = "HOME" if phone_present() else "AWAY"
    log(f"初期状態: {state}")
    absent_since = None
    arrive_streak = 0

    while True:
        present = phone_present()
        now = time.time()

        if state == "HOME":
            if present:
                absent_since = None
            else:
                if absent_since is None:
                    absent_since = now
                elif now - absent_since >= AWAY_THRESHOLD_SEC:
                    state = "AWAY"
                    absent_since = None
                    arrive_streak = 0
                    log("不在と判定しました (次にスマホが戻ったら帰宅として喋ります)")

        elif state == "AWAY":
            if present:
                arrive_streak += 1
                if arrive_streak >= ARRIVE_CONFIRM_COUNT:
                    state = "HOME"
                    arrive_streak = 0
                    log("帰宅を検知しました！")
                    on_arrive_home()
            else:
                arrive_streak = 0

        time.sleep(CHECK_INTERVAL_SEC)


if __name__ == "__main__":
    main()
