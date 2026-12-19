#!/usr/bin/env bash
# 声の音声ファイル (okaeri.mp3 / okaeri.wav) が小さいときに、最大音量まで大きくする。
#
#   ./scripts/normalize_voice.sh okaeri.mp3          音が割れない最大まで上げる (ピークを -1.5 dB に)
#   ./scripts/normalize_voice.sh okaeri.mp3 -3       もう少し控えめ (ピークを -3 dB に)
#
# - ffmpeg が要ります (sudo apt install ffmpeg)
# - 元のファイルは okaeri.orig.mp3 として残します (初回だけ)。何度やり直しても、いつも元から作り直すので、
#   少しずつ重ねて大きくなることはありません。戻すときは、okaeri.orig.mp3 を okaeri.mp3 に戻すだけです
# - 上げるのは「いちばん大きい瞬間が、割れる手前になる」まで。音量つまみ (volume_percent) とは別の、ファイルそのものの大きさです
set -euo pipefail

file="${1:-}"
target="${2:--1.5}"
MAX_GAIN_DB=30

if [[ -z "$file" || ! -f "$file" ]]; then
  echo "使い方: $0 okaeri.mp3 [ピークの目標 dB (初期値 -1.5)]" >&2
  exit 1
fi
if ! command -v ffmpeg >/dev/null; then
  echo "ffmpeg がありません: sudo apt install ffmpeg" >&2
  exit 1
fi
if ! [[ "$target" =~ ^-[0-9]+(\.[0-9]+)?$ ]]; then
  echo "目標は、-1.5 のような 0 未満の数にしてください: $target" >&2
  exit 1
fi

ext="${file##*.}"
backup="${file%.*}.orig.${ext}"
[[ -e "$backup" ]] || cp -p "$file" "$backup"   # 元のファイル (初回だけ残す)

peak() { # ファイルの、いちばん大きい瞬間 (dB。0 に近いほど大きい)
  ffmpeg -hide_banner -nostats -i "$1" -af volumedetect -f null - 2>&1 \
    | sed -n 's/.*max_volume: \(-\{0,1\}[0-9.]*\) dB.*/\1/p' | tail -1
}

before="$(peak "$backup")"
if [[ -z "$before" ]]; then
  echo "音量を測れませんでした (音声ファイルとして読めません): $backup" >&2
  exit 1
fi
gain="$(awk -v t="$target" -v m="$before" 'BEGIN { printf "%.1f", t - m }')"

if awk -v g="$gain" 'BEGIN { exit !(g <= 0.5) }'; then
  echo "元のファイルのピークは ${before} dB で、すでに十分大きいため、変えません。"
  cp -p "$backup" "$file"
  exit 0
fi
if awk -v g="$gain" -v max="$MAX_GAIN_DB" 'BEGIN { exit !(g > max) }'; then
  echo "上げる量が ${gain} dB と大きすぎます (上限 ${MAX_GAIN_DB} dB)。ほぼ無音のファイルでは？ 変えません。" >&2
  exit 1
fi

tmp="$(mktemp --suffix=".${ext}")"
trap 'rm -f "$tmp"' EXIT
case "${ext,,}" in
  wav) codec=(-codec:a pcm_s16le) ;;
  *)   codec=(-codec:a libmp3lame -q:a 2) ;;
esac
ffmpeg -hide_banner -loglevel error -y -i "$backup" -af "volume=${gain}dB" "${codec[@]}" "$tmp"
after="$(peak "$tmp")"
cat "$tmp" > "$file"

echo "元のファイル: $backup (ピーク ${before} dB)"
echo "${gain} dB 上げました → $file (ピーク ${after} dB)"
echo "鳴らして確かめる:  python3 -m okaeri --test-sound"
