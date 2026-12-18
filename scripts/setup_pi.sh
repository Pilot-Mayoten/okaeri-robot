#!/usr/bin/env bash
# おかえりロボに必要な部品を、Pi にまとめて入れる。
#
#   sudo ./scripts/setup_pi.sh
#
# 入れるもの:
#   mpg123          mp3 の再生
#   open-jtalk 他   音声ファイルが無いときの読み上げ (辞書と音声を含む)
#   iputils-ping    ping (iPhone の確認)
#   alsa-utils      音量の設定 (amixer) と音の確認 (aplay)
#   git             コードの取得・更新
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "sudo をつけて実行してください: sudo $0" >&2
  exit 1
fi

apt-get update
apt-get install -y \
  mpg123 git iputils-ping alsa-utils \
  open-jtalk open-jtalk-mecab-naist-jdic hts-voice-nitech-jp-atr503-m001

echo
echo "完了しました。次を打って、音を確認してください:"
echo "  python3 -m okaeri --test-sound"
