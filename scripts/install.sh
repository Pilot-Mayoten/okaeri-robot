#!/usr/bin/env bash
# おかえりロボを systemd サービスとして Pi に入れる。
#
#   sudo ./scripts/install.sh            インストールして起動
#   sudo ./scripts/install.sh uninstall  止めて削除
#
# このスクリプトを置いたフォルダ (リポジトリ) と、sudo を打った人のユーザーで動くサービスにする。
set -euo pipefail

UNIT=/etc/systemd/system/okaeri.service
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-}"

if [[ $EUID -ne 0 ]]; then
  echo "sudo をつけて実行してください: sudo $0 ${1:-}" >&2
  exit 1
fi

if [[ "${1:-}" == "uninstall" ]]; then
  systemctl disable --now okaeri 2>/dev/null || true
  rm -f "$UNIT"
  systemctl daemon-reload
  echo "削除しました"
  exit 0
fi

if [[ -z "$RUN_USER" || "$RUN_USER" == "root" ]]; then
  echo "root ではなく、普通のユーザーから sudo で実行してください (sudo ./scripts/install.sh)" >&2
  exit 1
fi
if [[ ! -f "$HERE/config.toml" ]]; then
  echo "config.toml がありません。先に作ってください:" >&2
  echo "  cp config.example.toml config.toml  &&  nano config.toml" >&2
  exit 1
fi
if ! command -v mpg123 >/dev/null; then
  echo "注意: mpg123 が入っていません (sudo apt install mpg123)。音声ファイルを再生できません" >&2
fi

# 設定が正しいか、サービスにする前に確かめる
sudo -u "$RUN_USER" bash -c "cd '$HERE' && python3 -m okaeri --probe" || [[ $? -le 2 ]]

sed -e "s|__USER__|$RUN_USER|g" -e "s|__INSTALL_DIR__|$HERE|g" \
  "$HERE/systemd/okaeri.service" > "$UNIT"
systemctl daemon-reload
systemctl enable --now okaeri
sleep 2
systemctl --no-pager --lines=10 status okaeri || true
echo
echo "ログを見る:   journalctl -u okaeri -f"
echo "設定を変えた: sudo systemctl restart okaeri"
