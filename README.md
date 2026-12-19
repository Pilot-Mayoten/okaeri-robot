# okaeri-robot

Raspberry Pi で作る「おかえりロボ」。住人が帰宅した時だけ、音声で「おかえりなさい！」と言います。

## 仕組み

- センサーは使わず、iPhone が自宅 Wi-Fi にいるかどうかを、Pi から `ping` で確認して在不在を判定します
- iPhone が30分以上見えなくなったら「不在」、再び見えたら「帰宅」と判定して、1回だけ喋ります
- 出発時・在宅中・再起動直後・ネットワーク断では喋りません

詳しい仕様は [SPEC.md](SPEC.md) を見てください。

## 状態

v1 は実装済みで、Raspberry Pi 3B+ 上で systemd サービスとして動いています (2026-12-19 時点)。

- 単体テスト 48 件が通ります。
- 実機で、再起動後に在宅なら喋らないこと、30分以上の不在のあと帰宅で1回だけ喋ることを確認しています。
- 実機での測定結果と、そこで決めた値 (確認間隔5秒・不在判定30分) は、[SPEC.md](SPEC.md) の10章にあります。
- 残る弱点は、iPhone が30分を超えて見えないと、在宅のまま誤って喋る可能性があることです (「制限と注意」を参照)。

### 誤作動を防ぐ仕組み

| 場面 | 動き |
|---|---|
| 在宅中 | 何もしない |
| 出発 (HOME → AWAY) | 喋らない |
| 30分未満の外出 | 不在と判定しないので、喋らない |
| 帰宅 (AWAY → HOME) | 2回連続で見えたら確定し、**1回だけ**喋る。次に AWAY になるまで二度と喋らない |
| Pi の再起動 | その時点の在不在を初期状態にする。iPhone の応答が遅れても、起動後60秒は「見えない」を結論にしない |
| ルーター再起動・回線断 | ルーターにも届かない間は「ネットワーク断」とみなし、状態を変えない。不在時間にも数えない |

## 必要なもの

- Raspberry Pi 3 Model B+ (Raspberry Pi OS、Python 3.11 以上)
- USB給電 + AUX (3.5mm) 入力の小型スピーカー (常時ON)。Pi の 3.5mm ジャックに繋ぎます
- iPhone と Pi が、**同じ Wi-Fi** に繋がっていること

## 設置手順

以下は Pi 上のターミナルで打ちます (Pi にキーボードとモニターを繋ぐか、SSH で入ります。SSH は必須ではありません)。

### 1. コードを取る

```bash
git clone https://github.com/pilot-mayoten/okaeri-robot.git
cd okaeri-robot
```

### 2. 部品を入れる

打ち間違えないよう、スクリプトにまとめてあります (1 で取ったフォルダの中で打ちます)。

```bash
sudo ./scripts/setup_pi.sh
```

入るものは、mp3 再生 (`mpg123`)、`ping`、音量設定 (`amixer`)、`git`、読み上げ (Open JTalk と、辞書・音声) です。読み上げは、音声ファイル (`okaeri.mp3` / `okaeri.wav`) が無いときだけ使います。

### 3. 設定を作る

```bash
cp config.example.toml config.toml
nano config.toml
```

**最低限、`phone_ip` を書き換えます。** iPhone の「設定 > Wi-Fi > 自宅Wi-Fiの ⓘ > IPアドレス」の数字です (「ルーター」の欄ではありません)。各項目の説明は、ファイルの中のコメントにあります。

`config.toml` は `.gitignore` に入っていて、GitHub には上がりません。

音声ファイルを使う場合は、`okaeri.mp3` か `okaeri.wav` をこのフォルダに置きます (作り方は「声を変える」を見てください)。

### 4. 確認する

iPhone の画面を点けたまま、次を打ちます。

```bash
python3 -m okaeri --probe
```

iPhone が同じ Wi-Fi にいれば、`判定: PRESENT` と出ます。

| 判定 | 意味 |
|---|---|
| `PRESENT` | iPhone に届いている |
| `ABSENT` | iPhone に届かない (ネットワークは生きている)。`phone_ip` が違うか、iPhone の IP が変わっている |
| `UNKNOWN` | ルーターにも届かない。Pi の Wi-Fi 接続を確認する |

次に、音を出します。スピーカーの電源を入れ、音量つまみは小さめにしてから打ってください。

```bash
python3 -m okaeri --test-sound
```

### 5. 自動起動にする

```bash
sudo ./scripts/install.sh
```

systemd のサービスとして入り、Pi の起動時に自動で始まります。異常終了したら、10秒後に自動で再起動します。

```bash
journalctl -u okaeri -f          # ログを見る (Ctrl+C で抜ける)
sudo systemctl restart okaeri    # 設定を変えたあと
sudo ./scripts/install.sh uninstall   # 削除
```

ログは `okaeri.log` (リポジトリ直下) にも残ります。512KB を超えたら切り替わり、古いものは3世代だけ残します。

## 声を変える

音声ファイルがあれば、読み上げより先に、そちらを再生します。何も置かなければ、Pi の読み上げ (機械的な声) になります。かわいい声にするには、PC で音声ファイルを作って、Pi に渡します。

1. PC に、無料の音声合成ソフト [VOICEVOX](https://voicevox.hiroshiba.jp/) を入れます。
2. 好きなキャラクターの声を選び、「おかえりなさい！」と入力して、WAV で書き出します (名前は `okaeri.wav`)。
3. Pi に渡します。PC のコマンドプロンプトで、`okaeri.wav` のあるフォルダに移動して、打ちます (ユーザー名とホスト名は、自分の Pi のもの)。

```bash
scp okaeri.wav ユーザー名@ホスト名.local:~/okaeri-robot/
```

4. Pi で、`okaeri-robot` フォルダに `okaeri.wav` が届いたら、サービスを再起動して、音を確認します。`config.toml` は書き換えなくて大丈夫です (`okaeri.mp3` が無ければ、`okaeri.wav` を自動で探します)。

```bash
sudo systemctl restart okaeri
python3 -m okaeri --test-sound
```

`.mp3` でも `.wav` でも使えます。両方あるときは、`config.toml` の `audio_file` で指定した名前 (初期値は `okaeri.mp3`) が優先です。

VOICEVOX のキャラクターの声には、それぞれ利用規約があります。自分の家で使うのは問題ありませんが、公開するときは、クレジット表記 (例: `VOICEVOX:ずんだもん`) が必要です。音声ファイルは `.gitignore` に入れてあり、GitHub には上がりません。

## 動作確認 (受け入れテスト)

待ち時間を短くしたいときは、`config.toml` の `away_threshold_sec` を一時的に `60` などにして、サービスを再起動します。確認が終わったら `1800` に戻します。

| 項目 | やり方 | 期待する結果 |
|---|---|---|
| 在宅中に喋らない | 1時間放置し、`journalctl -u okaeri` を見る | `帰宅を検知しました` が出ない |
| 外出 → 帰宅で1回だけ | 家を出て30分以上たってから戻る。または、iPhone の Wi-Fi をオフにして30分待ち、オンに戻す | `不在と判定しました` のあと、戻ったときに1回だけ喋る |
| 短い外出 | iPhone の Wi-Fi を5分だけオフにして、オンに戻す | 喋らない |
| Pi の再起動 | 在宅中に `sudo reboot` | 起動後のログが `初期状態: HOME` で、喋らない |
| ルーター再起動・回線断 | ルーターは触れないことが多いので、代わりに Pi の Wi-Fi を15分切る (下記) | 喋らない。復旧後も、iPhone が見えれば喋らない |
| 音量 | `python3 -m okaeri --test-sound` を、玄関から離れた場所で聞く | 聞き取りやすく、うるさすぎない。`volume_percent` で調整する |

Pi の Wi-Fi を15分だけ切るには、Pi 本体のターミナルで次を打ちます (SSH 越しだと接続が切れて見えなくなります)。NetworkManager を使っている OS の場合です。

```bash
sudo sh -c 'nmcli radio wifi off; sleep 900; nmcli radio wifi on'
```

### iPhone が見えない時間を測る

iPhone は、画面を消して眠ると、ping に応答しなくなります。「不在」と判定される `away_threshold_sec` (30分) に対して、実際に見えない時間にどれだけ余裕があるかを、ログから集計できます。

```bash
python3 -m okaeri --report
```

`ABSENT` が続いた時間が長い順に出て、閾値までの余裕も分かります。直近の数時間だけ見たいときは、`--hours` をつけます (設定を変えた後の確認などに便利です)。

```bash
python3 -m okaeri --report --hours 2
```

余裕が少ないときは、`config.toml` で次を調整します。

- `poll_interval_sec` を小さくする。初期値は5秒で、iPhone が一瞬だけ起きたときを拾いやすくしてあります
- `away_threshold_sec` を大きくする。ただし、その時間より短い外出では、帰宅しても喋らなくなります

## 制限と注意

- **iPhone の IP が変わると、検知できなくなります。** 共用回線などでルーターの DHCP 予約ができない場合、IP は固定されません。`--probe` が `ABSENT` になったら、iPhone の「IPアドレス」を確認して、`config.toml` の `phone_ip` を書き換えてください。
- iPhone を使わずに長く置くと、Wi-Fi から切れることがあります。30分以上切れたまま戻ると、帰宅と判定して喋ります。実機では、充電せずに放置した iPhone が、10分以上見えなくなることがありました ([SPEC.md](SPEC.md) の10章)。
- 共用 Wi-Fi が端末どうしの通信を遮断している (AP分離) と、Pi から iPhone に届きません。`--probe` で確認できます。
- 他の人の iPhone や、同じ IP を取った別の端末が、`phone_ip` に応答すると、誤って在宅と判定します。

## 開発

```bash
python3 -m unittest discover -s tests -t .
```

- `okaeri/tracker.py`: 在不在の状態遷移 (時刻と観測だけで動く)
- `okaeri/detector.py`: `ping` による観測 (PRESENT / ABSENT / UNKNOWN)
- `okaeri/speaker.py`: 音声の再生 (音声ファイル (mp3 / wav) → 読み上げの順)
- `okaeri/app.py`: 監視ループ。帰宅時の処理は `on_arrive_home()` にまとめてあり、v2 の赤外線操作はここに足します
