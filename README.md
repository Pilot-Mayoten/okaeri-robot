# okaeri-robot (おかえりロボ v1)

Raspberry Pi 3 Model B+ で動く、帰宅検知ロボットです。
**住人が帰宅した時だけ**、3.5mm ジャックのスピーカーから「おかえりなさい！」と言います。
出発時・在宅中・Pi の再起動直後・ルーターの再起動中には喋りません (誤作動で喋らないことを最優先にしています)。

仕様は [SPEC.md](SPEC.md)。v1 の範囲は「帰宅検知と音声再生」だけです。

## 仕組み

センサーは使わず、iPhone が自宅 Wi-Fi にいるかを `ping` で 20 秒ごとに確認します。

| 状態 | 条件 | 喋る? |
|---|---|---|
| 起動直後 | その時点で iPhone が見えれば HOME、見えなければ AWAY で開始 | 喋らない |
| HOME → AWAY | iPhone が **連続 600 秒** 見えない | 喋らない |
| AWAY → HOME (帰宅) | iPhone が **連続 2 回** 見えた | **1 回だけ喋る** |
| それ以外 | | 喋らない |

誤作動対策 (どれも自動テストで確認済み。`tests/`):

- iPhone が見えない時、**ルーター(ゲートウェイ)にも ping** します。ルーターにも届かなければ「ネットワーク断」とみなし、
  状態を変えず、不在時間も数えません (ルーター再起動・回線瞬断・Pi の Wi-Fi 切断で喋らない)。
- 時間は `time.monotonic` で測ります (Pi には RTC が無く、起動後の時刻同期で時計が飛ぶため)。
  観測の間隔が大きく空いた場合も、不在時間をリセットします。
- 起動直後にネットワークが未接続の間は、何も判断しません。
- 起動直後に iPhone が見えなくても、`startup_grace_sec` (既定 120 秒) の間は AWAY に確定せず待ちます
  (停電復旧で Pi とルーターが同時に起動し、iPhone の再接続が遅れても在宅中に喋らないため。仕様の字面からの意図的な追加で、120 秒で確定済み)。
- 音量を設定できない時、再生コマンドが失敗した時は、再試行も別手段での再生もしません (二重に・想定外の音量で喋らない)。
- 音声の出力先は ALSA デバイスを明示して 3.5mm ジャックに固定します。既定出力 (HDMI 等) には流しません。
- 設定ファイルの項目名の typo はエラーにします (黙って既定値で動くことを防ぐ)。

帰宅の確定は、iPhone が Wi-Fi に再接続してから概ね「確認間隔 20 秒 × 確認回数 2」= 20〜40 秒 + ping の所要時間です。
iPhone が Wi-Fi に再接続するタイミング自体は、こちらでは制御できません。

## ファイル構成

```
okaeri/                 本体 (Python 標準ライブラリのみ。Python 3.9 以上)
  detector.py             在不在の状態遷移 (純粋ロジック)
  probe.py                ping による観測 (在 / 不在 / 不明)
  audio.py                音声再生 (mpg123 / Open JTalk, 3.5mm 固定)
  hooks.py                on_arrive_home() ← v2 の赤外線操作はここに足す
  app.py, __main__.py     検知ループ・ログ・CLI
config.example.ini      設定ファイルのサンプル (項目の説明つき)
systemd/okaeri-robot.service
tests/                  自動テスト (PC 上で実行)
SPEC.md                 仕様書
```

## 設置に必要なもの

- Pi の OS はインストール済み (Raspberry Pi OS 想定)。Pi 側で端末が使えること
  (キーボード+モニター、または SSH のどちらでも可)。
- ルーターで iPhone に固定IP (DHCP 予約) を割り当てる。
- iPhone の 設定 > Wi-Fi > 自宅SSID > 「プライベートWi-Fiアドレス」を、**そのSSIDではオフ (固定)** にする。
  これを忘れると MAC が変わって DHCP 予約が外れます。
- `okaeri.mp3` (「おかえりなさい！」の音声ファイル)。無い場合は Open JTalk で読み上げますが、
  音声ファイルのほうが確実で軽いです。リポジトリには含めていません (`.gitignore` 済み)。

## PC での開発とテスト

```bash
python3 -m unittest discover -s tests          # 全テスト (約 45 秒。E2E 含む。Linux/macOS/WSL)
python3 -m unittest tests.test_detector tests.test_units   # 高速なものだけ (1 秒未満)
```

E2E (`tests/test_e2e_fake_bins.py`) は、偽の `ping`/`mpg123`/`amixer` を PATH に置いて実プロセスを動かし、
「在宅 → ルーター再起動 → 短い外出 → 長い外出と帰宅」を通します。
**実機の音声デバイスと実際の iPhone は PC では試せません。** その確認は下の「動作確認」と「受け入れテスト」で行います。

## Pi への設置手順

実機への SSH 接続は必須ではありません。**Pi の端末上で実行するコマンド** と、
**ファイルを Pi に渡す手段** (SSH の `rsync`、または USB メモリ) を分けて書きます。

### 1. ファイルを Pi に入れる

**方法A (いちばん簡単): Pi から GitHub を直接 clone する。** Pi がインターネットに繋がっていれば、これだけです
(リポジトリは public なので認証は不要)。Pi の端末で:

```bash
sudo apt install -y git
git clone -b claude/cool-clarke-054i25 https://github.com/Pilot-Mayoten/okaeri-robot.git /tmp/okaeri-robot
```

(`main` にマージ済みなら `-b ...` は不要です。)
音声ファイル `okaeri.mp3` だけは git に入っていないので、方法B/C で別に渡します (下の注参照)。

**方法B: PC から SSH (`rsync`) で渡す。**

PC で、リポジトリのルートから (`<user>` と `<pi-host>` は自分の Pi のもの):

```bash
rsync -av okaeri config.example.ini systemd <user>@<pi-host>:/tmp/okaeri-robot/
rsync -av okaeri.mp3 <user>@<pi-host>:/tmp/okaeri-robot/    # 音声ファイルがある場合
```

**方法C: USB メモリ。** `okaeri/` `config.example.ini` `systemd/` `okaeri.mp3` を USB メモリに入れて
Pi に挿し、Pi の端末で `/tmp/okaeri-robot/` にコピーしてください。

以降は Pi の端末で実行します。`okaeri.mp3` は `/tmp/okaeri-robot/okaeri.mp3` に置いてください (手順3でコピーされます)。

### 2. パッケージと実行ユーザー

```bash
sudo apt update
sudo apt install -y python3 mpg123 alsa-utils iputils-ping iproute2
# 音声ファイルが無い場合のフォールバック用 (任意)
sudo apt install -y open-jtalk open-jtalk-mecab-naist-jdic hts-voice-nitech-jp-atr503-m001
```

```bash
sudo useradd --system --no-create-home --groups audio --shell /usr/sbin/nologin okaeri
```

### 3. 配置と設定

```bash
sudo mkdir -p /opt/okaeri-robot
sudo cp -r /tmp/okaeri-robot/okaeri /opt/okaeri-robot/
sudo cp /tmp/okaeri-robot/config.example.ini /opt/okaeri-robot/config.ini
sudo cp /tmp/okaeri-robot/okaeri.mp3 /opt/okaeri-robot/ || true
sudo cp /tmp/okaeri-robot/systemd/okaeri-robot.service /etc/systemd/system/
sudo nano /opt/okaeri-robot/config.ini        # [phone] ip に iPhone の固定IPを書く (必須)
sudo chown -R root:okaeri /opt/okaeri-robot
sudo chmod -R g+rX,o-rwx /opt/okaeri-robot
```

### 4. 出力先 (3.5mm ジャック) の確認

```bash
aplay -l
```

「Headphones」(bcm2835 Headphones) のカードが 3.5mm ジャックです。カード名が違う場合は、
`config.ini` の `alsa_device` (`plughw:CARD=<カード名>,DEV=0`) と `mixer_card` を直します。
ミキサーの名前は `amixer -c <カード名> scontrols` で確認して `mixer_control` に書きます。

### 5. 自己診断 → 観測 → 試し打ち → 起動

```bash
cd /opt/okaeri-robot
sudo -u okaeri python3 -m okaeri --check          # NG が無いこと (WARN は内容を読む)
sudo -u okaeri python3 -m okaeri --probe          # iPhone が Wi-Fi にいる時に PRESENT
sudo -u okaeri python3 -m okaeri --test-speak     # 挨拶を 1 回再生 (音量調整用)
```

`--probe` は、iPhone の Wi-Fi をオフにすると `ABSENT`、ルーターの電源を切ると `UNKNOWN` になります。
音量が合うまで `volume_percent` を直して `--test-speak` を繰り返します (スピーカー本体のつまみは中ほどに固定し、
大きすぎる/小さすぎる場合は先にこちらを調整するとやりやすいです)。

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now okaeri-robot
systemctl status okaeri-robot
```

ログの見方:

```bash
journalctl -u okaeri-robot -f                 # リアルタイム
tail -f /var/log/okaeri-robot/okaeri.log      # ファイル (1MB × 6 世代でローテーション)
```

設定を変えたら `sudo systemctl restart okaeri-robot`。再起動しても喋りません。

## 設定項目 (config.ini)

詳しい説明は `config.example.ini` の各項目のコメントを参照してください。

| セクション | 項目 | 既定値 | 内容 |
|---|---|---|---|
| phone | `ip` | (必須) | iPhone の固定IP。空だと起動しない |
| detection | `poll_interval_sec` | 20 | 確認間隔 (秒) |
| detection | `away_threshold_sec` | 600 | 連続でこの秒数見えなければ不在 |
| detection | `arrive_confirm_count` | 2 | 帰宅確定に必要な連続確認回数 |
| detection | `ping_count` | 3 | 1回の確認で送る ping 数 (1回でも応答すれば「見えた」) |
| detection | `ping_timeout_sec` | 2 | ping の応答待ち秒数 |
| detection | `gateway_ip` | (空=自動) | ネットワーク断の判定に使うルーターのIP |
| detection | `startup_grace_sec` | 120 | 起動直後に iPhone が見えなくても不在に確定せず待つ秒数 (0 で無効) |
| audio | `greeting_text` | おかえりなさい！ | 音声ファイルが無い時の読み上げ文言 |
| audio | `audio_file` | okaeri.mp3 | 再生する音声ファイル (相対パスは config.ini 基準) |
| audio | `alsa_device` | plughw:CARD=Headphones,DEV=0 | 出力先 (3.5mm ジャック) |
| audio | `mixer_card` / `mixer_control` | Headphones / Headphones | 音量調整に使うミキサー |
| audio | `volume_percent` | 50 | 音量 (0〜100)。時間帯では変えない |
| audio | `play_timeout_sec` | 30 | 再生の打ち切り秒数 |
| logging | `level` / `file` / `max_bytes` / `backup_count` | INFO / /var/log/okaeri-robot/okaeri.log / 1000000 / 5 | ログ。ローテーションで増え続けない |
| logging | `heartbeat_interval_sec` | 1800 | 「稼働中」を記録する間隔 (0 で無効) |

## 動作確認: 受け入れテスト (SPEC 8章)

すべて Pi 実機とご自身の iPhone で行います。結果はログで確認できます。
**「発声」の行は、帰宅時以外には絶対に出てはいけません**。

```bash
grep -E "発声|帰宅|HOME|AWAY|初期状態|ネットワーク" /var/log/okaeri-robot/okaeri.log
```

ログの意味: `初期状態 HOME/AWAY` = 起動時の判定 / `HOME -> AWAY 不在と判定` = 出発 (喋らない) /
`HOME 帰宅を検知` + `発声 完了` = 帰宅 / `ネットワーク断または観測不能` = ルーター等が落ちている間 (状態不変) /
`iPhone が見えない` `iPhone を確認` = 観測の変化点 (在宅中に長く出るなら下の「トラブルシュート」参照)。

### 1. 在宅中に喋らない (1時間放置)
1. サービスを起動し、iPhone を家に置いたまま (画面ロック・スリープのまま) 1 時間以上放置する。
2. 合格: ログに `発声` が 0 回。`初期状態 HOME` のあと `稼働中 state=HOME` が 30 分ごとに出ている。
3. `iPhone が見えない` が出ていたら、その継続時間を確認する (後述)。`HOME -> AWAY` が出たら不合格。

### 2. 外出 (10分以上) → 帰宅で 1 回だけ喋る。ドアを開けたタイミングで聞こえる
1. 在宅状態で iPhone を持って外出し、**10 分以上** 経ってから戻る。
2. 合格: 外出中に `HOME -> AWAY 不在と判定` (発声なし)。戻ったときに `帰宅を検知` と `発声 完了` が **1 回だけ**。
   ドアを入った時点で聞こえる (iPhone の再接続待ちを含め、数十秒の遅れは仕様どおり)。
3. 合格後、そのまま 10 分在宅して追加の発声が無いこと。

### 3. 短い外出 (10 分未満) では喋らない
1. 5〜8 分ほど iPhone を持って外出して戻る。
2. 合格: `発声` なし、`HOME -> AWAY` なし。

### 4. Pi を再起動しても、在宅中なら喋らない
1. iPhone が家にある状態で `sudo reboot`。
2. 合格: 起動後のログが `初期状態 HOME` で、`発声` なし。
3. 追加確認 (停電復旧の再現): Pi とルーターの電源を同時に抜き差しする。Pi が先に起動して iPhone が遅れて戻っても
   `発声` なし (`startup_grace_sec` の範囲内で戻る場合)。

### 5. ルーターを再起動しても誤って喋らない
1. iPhone が家にある状態で、ルーターを再起動する (Pi は起動したまま)。
2. 合格: ログに `ネットワーク断または観測不能。状態は変更しません (state=HOME)` → `ネットワーク観測が復旧`。
   `HOME -> AWAY` も `発声` も無い。
3. もう一歩: 外出中 (AWAY) にルーターを再起動し、戻ったときに喋るのは **1 回だけ** であること。

### 6. 音量が玄関〜洋室ドアで聞き取りやすく、うるさすぎない
1. 設置場所 (居室のドアを入ってすぐ、スピーカーはドア側) で `--test-speak` を実行する。
2. 玄関と洋室ドアの位置で聞き取れ、深夜でも許容できる音量になるまで `volume_percent` を調整する。
   (深夜も同じ音量にする仕様のため、**夜に出しても許容できる音量** を基準に決める。)

## トラブルシュート

- **在宅中に `HOME -> AWAY` が出る / 喋る**: iPhone がスリープ中に ping に 10 分以上応答していません。
  ログの `iPhone が見えない` の継続時間を確認してください。まず iPhone 側の固定IP・プライベートWi-Fiアドレス設定を再確認。
  それでも解消しない場合は **未決事項 3** (検知方法の追加提案) を参照。
- **何も喋らない**: `--check`、`journalctl -u okaeri-robot` を確認。`音量を設定できないため再生しません` が出る場合は
  `mixer_card` / `mixer_control` が違います (`amixer -c Headphones scontrols`)。
- **HDMI や別の出力から鳴る/鳴らない**: `alsa_device` を `aplay -l` の結果に合わせる。
  PipeWire/PulseAudio が動いているデスクトップ版 OS では、ALSA を直接開けず `device busy` になる場合があります (**未決事項 2**)。
- **サービスが再起動を繰り返さず止まっている**: 設定エラー (終了コード 78)。`journalctl -u okaeri-robot` に理由が出ます。

## v2 以降への拡張点

`okaeri/hooks.py` の `on_arrive_home()` が「帰宅が確定した瞬間に 1 回だけ」呼ばれます。
照明・エアコンの赤外線操作 (v2) はここに足します。v1 では音声再生だけです。

## 未決事項 (仕様に無く、決め打ちしていない/暫定のもの)

実装中に仕様だけでは決まらなかった点です。暫定の扱いを書いています。回答に応じて直します。

1. ~~起動直後の猶予 (`startup_grace_sec`)~~ **確定**: 仕様の字面 (起動時の最初の観測で決める) だと、停電復旧で Pi が先に起動し
   iPhone の再接続が遅れた場合に在宅中に喋るため (テストで再現済み)、120 秒の猶予を入れる。`0` で仕様の字面どおり。
2. **Pi の OS の種類 (Bullseye / Bookworm、Lite / デスクトップ)**: 音声出力先の指定 (`alsa_device`) は ALSA 直指定で、
   `Headphones` というカード名を前提にした暫定値です。`aplay -l` の結果を教えてください。
   デスクトップ版 (PipeWire) の場合は再生方法を変える必要があるかもしれません。
3. **iPhone のスリープ時の ping 取りこぼし**: 受け入れテスト 1 が通らない場合の代替として、
   ARP 確認 (`arping` / `ip neigh`) の併用を **提案** します (SPEC 4章により、勝手には入れていません)。
   `probe.py` の `observe()` に足す形で対応できます。
4. **`okaeri.mp3` の用意**: 誰がどう用意するか (録音/合成)。public リポジトリのため、権利関係が分からない音声は
   コミットしない前提で `.gitignore` に入れました。リポジトリに含めてよいか。
5. **帰宅検知の遅れ**: 20 秒 × 2 回で 20〜40 秒の遅れがあります。ドアを開けた瞬間に近づけたい場合、
   AWAY 中だけ確認間隔を短くする案があります (仕様外なので未実装)。
6. **音量の制御方式**: ALSA のハードウェアミキサー (`amixer`) で設定します。設定できなければ再生しません。
   ソフトウェア音量 (mpg123 の `-f`) にする案もありますが、Open JTalk 経由の音声に効かないため採用していません。

その他の前提: 対象の iPhone は 1 台。夜間の発声抑制はしない (仕様: 深夜も同じ音量・文言)。
設定形式は、旧 OS の Python 3.9 に TOML パーサが無いため INI にしました。
