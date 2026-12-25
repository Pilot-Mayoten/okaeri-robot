# okaeri-robot

Raspberry Pi で作る「おかえりロボ」。住人が帰宅した時だけ、音声で「おかえりなさい！」と言います。

## 仕組み

- センサーは使わず、iPhone が自宅 Wi-Fi にいるかどうかを、Pi から `ping` で確認して在不在を判定します
- iPhone が30分以上見えなくなったら「不在」、再び見えたら「帰宅」と判定して、1回だけ喋ります
- 出発時・在宅中・再起動直後・ネットワーク断では喋りません
- (v1.1) 毎朝、Muse が作った「朝ブリーフ」の音声を、Pi のスピーカーで読み上げます。在宅中 (HOME) のときだけ、1日1回です。
  [朝ブリーフ (v1.1)](#朝ブリーフ-v11) を見てください
- (v1.4) 帰宅して挨拶を喋ったあと、Pi の中のプレイリストを自動で流します。不在判定で止まり、
  朝ブリーフ・挨拶の間は一時停止して自動再開します。[音楽の自動再生 (v1.4)](#音楽の自動再生-v14) を見てください

詳しい仕様は [SPEC.md](SPEC.md) を見てください。

## 状態

v1 は実装済みで、Raspberry Pi 3B+ 上で systemd サービスとして動いています (2026-12-19 時点)。

- 単体テスト 209 件が通ります (v1 の 48 件 + 朝ブリーフ + iPhone からの帰宅通知 + iPhone の IP の自動更新 + 再起動をまたぐ状態の保存 + 音楽の自動再生)。
- 実機で、再起動後に在宅なら喋らないこと、30分以上の不在のあと帰宅で1回だけ喋ることを確認しています。
- 実機での測定結果と、そこで決めた値 (確認間隔5秒・不在判定30分) は、[SPEC.md](SPEC.md) の10章にあります。
- v1.1 (朝ブリーフ) は、実装とテストまで済んでいます。**Tailscale を入れた実機での確認は、これからです** (受け入れテストは「朝ブリーフ (v1.1)」にあります)。
- v1.2 (iPhone からの帰宅通知) は、実装とテストまで済んでいます。**実機での確認は、これからです** (「iPhone からの帰宅通知 (v1.2)」)。2026-12-19 に、約4時間の外出のあと iPhone の IP が変わっていて、喋らなかったことが理由です。
- 残る弱点は、iPhone が30分を超えて見えないと、在宅のまま誤って喋る可能性があることです (「制限と注意」を参照)。

### 誤作動を防ぐ仕組み

| 場面 | 動き |
|---|---|
| 在宅中 | 何もしない |
| 出発 (HOME → AWAY) | 喋らない |
| 30分未満の外出 | 不在と判定しないので、喋らない |
| 帰宅 (AWAY → HOME) | 2回連続で見えたら確定し、**1回だけ**喋る。次に AWAY になるまで二度と喋らない |
| Pi の再起動 | **前回の在宅/不在を引き継ぐ** (`okaeri.state`)。眠った iPhone が応答しなくても、在宅のまま「帰宅」と喋らない。保存が無いとき (初めての起動など) だけ、その時点の在不在を初期状態にする (iPhone の応答が遅れても、起動後60秒は「見えない」を結論にしない) |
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

### 声が小さいとき

`volume_percent` を上げても足りないときは、音声ファイルそのものが小さい (録音が小さい) 可能性があります。
Pi で、`okaeri-robot` フォルダの中から、次を打ちます。ファイルの「いちばん大きい瞬間」が、音が割れる手前になるまで、大きくします。

```bash
sudo apt install ffmpeg
```

```bash
./scripts/normalize_voice.sh okaeri.mp3
```

- 元のファイルは `okaeri.orig.mp3` として残ります (初回だけ)。何度やっても、元から作り直すので、重ねて大きくなりません。戻すときは、`okaeri.orig.mp3` を `okaeri.mp3` に戻します
- 大きすぎるときは、目標を下げて打ち直します (例: `./scripts/normalize_voice.sh okaeri.mp3 -4`)
- 音声ファイルは再生のたびに読むので、サービスの再起動は要りません。`python3 -m okaeri --test-sound` で確かめます
- ファイルを大きくしても、まだ小さければ、`volume_percent` を、96 を目安に少しずつ上げます (100 は避けます)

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

## 朝ブリーフ (v1.1)

Muse が毎朝作る「朝ブリーフ」を、Pi のスピーカーから読み上げます。

```
Muse (tailnet)  --HTTPS POST (mp3 + トークン)-->  tailscale serve  -->  127.0.0.1:8787 (Pi の受け口)  -->  mpg123 -->  スピーカー
```

- **音声は Muse が作ります** (声と音楽。mp3)。Pi は、受け取った mp3 をそのまま再生するだけです。Pi では読み上げません
- **時刻は Muse が決めます**。Pi に予定は持たせません。Muse がその時刻に、音声を送ってきます
- 受け口は Pi の中 (127.0.0.1) でだけ待ち受けます。`tailscale serve` が、tailnet の中にだけ、HTTPS (MagicDNS 名) で見せます。
  自宅 Wi-Fi の中や、インターネットからは届きません。さらに、認証トークンで守ります
- 送り方 (ヘッダ・応答) は、Muse 向けの [docs/muse-brief-api.md](docs/muse-brief-api.md) にあります

### 再生される条件

| 条件 | 動き |
|---|---|
| 在宅判定が HOME | 再生する |
| AWAY (空き部屋) | 再生しない。応答 (`skipped_away`) とログに残す |
| 起動直後で、在不在がまだ決まっていない | 受け付けない (`503`)。Muse が少し待って、送り直す |
| 有効期限切れ | 再生しない (`expired`)。受け取った時点と、再生の直前の2回、確かめる |
| 同じ日付を再送した・Pi を再起動した | 再生しない (`duplicate`)。再生済みの記録 (`brief/state.json`) を、再起動しても忘れない |
| 帰宅の挨拶を再生中 | 終わるのを待ってから再生する (捨てない)。1秒の間をあける |
| 音量 | `brief_volume_start_percent` で小さく始めて、`brief_volume_ramp_sec` 秒かけて `brief_volume_percent` まで上げる。帰宅の挨拶の `volume_percent` とは別 |
| 音声の保管 | 再生が終わったら (スキップ・失敗でも) Pi から消す。予定の要約が入っているため。ログにも書かない |

v1 の動き (帰宅で1回だけ喋る、出発・在宅中・再起動直後は喋らない) は変わりません。`brief_enabled = false` (初期値) の間は、何も待ち受けず、v1 と同じです。

### 設置手順

以下は、すべて **Pi 上のターミナル** で、`okaeri-robot` フォルダの中で打ちます (別の場所を指定したものだけ、その旨を書いてあります)。

#### 1. Tailscale を入れて、tailnet に参加する

Tailscale の公式の導入スクリプトです (中身は、`curl -fsSL https://tailscale.com/install.sh` で先に読めます)。

```bash
curl -fsSL https://tailscale.com/install.sh | sh
```

**先に、手順 6 の A (ACL に `tagOwners` を足す) を済ませてください。** タグ方式で参加するには、タグが ACL に定義されている必要があります (定義が無いと、次のコマンドは失敗します)。

参加します。`--hostname` は、この Pi の名前です (勧めるのは `okaeri-pi`)。**この名前は、HTTPS 証明書の公開記録に載ります** (下の「注意」を読んでから決めてください)。

```bash
sudo tailscale up --hostname=okaeri-pi --advertise-tags=tag:okaeri-pi
```

画面に `https://login.tailscale.com/a/...` という URL が出ます。**それを PC やスマホのブラウザで開いて、承認してください** (ユーザー本人の作業です)。
承認されると、コマンドが終わります。確認します。

```bash
tailscale status
```

自分 (この Pi) と、`muse` が並んでいれば成功です。

#### 2. HTTPS 証明書を有効にする (ブラウザでの作業)

`tailscale serve` で HTTPS を使うには、tailnet で MagicDNS と HTTPS 証明書が有効になっている必要があります。
ブラウザで Tailscale の管理画面 (Admin console) の「DNS」を開き、「MagicDNS」と「HTTPS Certificates」を有効にします (ユーザー本人の作業です)。

#### 3. トークンを作って、設定する

トークンを作ります。画面に1行出ます。

```bash
python3 -m okaeri --gen-token
```

`config.toml` を開いて、次の2行を書き換えます (トークンは、いま出た文字列に置き換えます)。

```bash
nano config.toml
```

```toml
brief_enabled = true
brief_token = "ここにトークン"
```

`config.toml` を、自分だけが読めるようにします。

```bash
chmod 600 config.toml
```

**トークンは、チャット・GitHub・メールに書かないでください。** Muse には、ユーザーが Muse 側の安全な保管場所へ入れます。

> `config.example.toml` を新しくした版にそろえたい場合は、`config.example.toml` の「朝ブリーフ」の項目を、`config.toml` に写します。
> 書かなかった項目は、初期値が使われます。

#### 4. サービスを再起動して、受け口を確かめる

```bash
sudo systemctl restart okaeri
```

```bash
journalctl -u okaeri -n 20 --no-pager
```

`受け口を始めました (127.0.0.1:8787。...)` が出れば成功です。`始められません` が出たら、ポートが他で使われています。`config.toml` の `brief_port` を変えてください (手順 5 の転送先も同じにします)。

Pi の中から疎通を確かめます。`{"ok": true}` が返れば、受け口は動いています。

```bash
curl -s http://127.0.0.1:8787/okaeri/v1/health
```

#### 5. `tailscale serve` で、tailnet にだけ公開する

```bash
sudo tailscale serve --bg --https=443 http://127.0.0.1:8787
```

```bash
tailscale serve status
```

`https://<Pi の名前>.<tailnet 名>.ts.net (tailnet only)` のような行が出ます。**この URL が、Muse に渡すアドレスです** (ユーザー経由で渡します。リポジトリには書きません)。
`(tailnet only)` と出ていることを確かめてください。`(Funnel on)` と出たら、インターネットに公開されています。すぐ、公開の設定を消します。

```bash
sudo tailscale serve reset
```

そのあと、上の `tailscale serve --bg ...` をやり直します。

> **`tailscale funnel` は使いません。** 受け口がインターネットに公開されてしまいます。
>
> `tailscale serve` の書き方は、Tailscale のバージョンで変わることがあります。エラーが出たら、`tailscale serve --help` で、
> 「HTTPS で 443 番を、`http://127.0.0.1:8787` に転送する」書き方を探してください (この手順は、Tailscale を入れた実機での確認は、まだです)。

設定は Pi を再起動しても残ります。この Pi 自身から、HTTPS の経路まで通して確かめます (URL は、いま出たものに置き換えます)。

```bash
curl -s https://<Pi の名前>.<tailnet 名>.ts.net/okaeri/v1/health
```

#### 6. Muse からは、受け口のポートにだけ届くように制限する (タグ方式)

初期の Tailscale は、tailnet の中の端末どうしが、すべてのポートに届きます。Muse の端末からは、Pi の **443 だけ** に届くようにします。
Pi と Muse に **タグ** を付け、「Muse → Pi の tcp:443 だけ許可」の規則を足します。

作業はすべて、ブラウザで Tailscale の管理画面 (Admin console) を開いて、ユーザー本人が行います。
**順番が大事です。途中で、PC から Pi に届かなくならないよう、「足してから確かめて、最後に消す」順にしています。**

**A. タグを定義する (手順 1 の前)**

管理画面の「Access controls」(ポリシーファイル) を開きます。すでにある内容は消さず、`tagOwners` を足します (すでに `tagOwners` があれば、その中に2行を足します)。

```json
"tagOwners": {
  "tag:muse":      ["autogroup:admin"],
  "tag:okaeri-pi": ["autogroup:admin"]
}
```

保存します。ここでは、まだ何も制限されません。

**B. Pi をタグつきで参加させる**

手順 1 の `sudo tailscale up --hostname=okaeri-pi --advertise-tags=tag:okaeri-pi` を、Pi で打ちます。
すでにタグ無しで参加済みの Pi は、同じコマンドを打ち直します (`--hostname` も、もう一度つけます)。

**C. Muse の端末にタグを付ける**

管理画面の「Machines」で `muse` の「…」→「Edit ACL tags」を開き、`tag:muse` を選んで保存します。
タグを付けた端末は、ユーザーの持ち物ではなく、タグの持ち物として扱われます (鍵の期限も無期限になります)。
`muse` を、Muse が今ほかの用途で使っているときは、先にユーザーが確認してください。

**D. Muse → Pi の許可を足して、確かめる**

ポリシーファイルの `grants` に、次の1行を **足します** (既存の規則は、まだ消しません)。

```json
{ "src": ["tag:muse"], "dst": ["tag:okaeri-pi"], "ip": ["tcp:443"] }
```

同じファイルの `tests` に、次を足します。保存するとき、管理画面が、この期待どおりに動くか確かめてくれます (外れていると、保存できません)。

```json
"tests": [
  {
    "src": "tag:muse",
    "accept": ["tag:okaeri-pi:443"]
  }
]
```

> この段階では、`"deny": ["tag:okaeri-pi:22"]` を **入れないでください**。初期の全許可規則が残っているので、22 番にも届いてしまい、
> `deny` の確認が外れて、保存できなくなります。`deny` は E で足します。

保存したら、Muse からテスト音声を送ってもらい (受け入れテストの 6)、通ることを確かめます。

**E. (最後に) 「全員が全部に届く」初期規則を、置き換える**

D まで済んだ状態では、初期の「全員が全部に届く」規則 (`"src": ["*"], "dst": ["*"], "ip": ["*"]`) が残っているため、**まだ Muse は Pi の全ポートに届きます**。制限を効かせるには、この規則を消します。
消すと、ほかの通信も止まるので、**消す前に、必要な通信を許可する規則を足します**。自分の端末どうしと、自分の端末から Pi への通信です。

```json
{ "src": ["autogroup:member"], "dst": ["autogroup:self"],   "ip": ["*"] },
{ "src": ["autogroup:member"], "dst": ["tag:okaeri-pi"],    "ip": ["*"] }
```

足して保存してから、初期規則を消し、`tests` に `"deny": ["tag:okaeri-pi:22"]` を足して (Muse からは 443 以外に届かない確認)、保存します。そのあと、次の3つを確かめます。

- PC から Pi に、SSH できる
- Muse からテスト音声を送れる (受け入れテストの 6)
- 自分の PC・スマホどうしの、これまでの通信が使える

どれかが通らなければ、管理画面のポリシーファイルの履歴 (Version history) で、直前の版に戻せます。

制限なしで進めても、受け口はトークンで守られています。E は、急ぎません。

**(任意) Funnel を、tailnet の設定で使えなくする。** 新しい tailnet の初期設定には、メンバーが Funnel (インターネットへの公開) を使える
`nodeAttrs` の `"attr": ["funnel"]` が入っています。この受け口では Funnel を使わないので、そのブロックを消すと、誤って公開する事故を防げます (消さなくても動きます)。

#### 7. Muse に、アドレスとトークンを渡す

ユーザーから Muse へ、次の2つを渡します。

- アドレス: 手順 5 の `https://<Pi の名前>.<tailnet 名>.ts.net` (**この表記を1つに固定**)
- トークン: 手順 3 で作ったもの

Muse が最初に接続するとき、ユーザーの承認が1回要ります。そのあと、受け入れテストの 6 で、Muse からテスト音声を送ってもらいます。

### 朝ブリーフの受け入れテスト

テスト音声 (数十秒以上の mp3) を1つ用意します。Muse の承認済みサンプルがあれば、それが最適です (長さを確かめられます)。
PC から Pi に、`scp` で `okaeri-robot` フォルダに置きます (PC のコマンドプロンプトで、ファイルのあるフォルダに移動して打ちます)。

```bash
scp brief-test.mp3 ユーザー名@ホスト名.local:~/okaeri-robot/
```

以降、**Pi のターミナル** で、`okaeri-robot` フォルダの中で打ちます。

**テストには、本物と違う日付 (`2000-01-01` など) を使います。** 今日の日付で試すと、今朝のブリーフが「再生済み」になって、本番が鳴らなくなります。
テストの結果は、`--report` で見られます。

| # | 項目 | やり方 | 期待する結果 |
|---|---|---|---|
| 1 | テスト音声が鳴る | 在宅のまま、下の 1 を打つ | `HTTP 202` `accepted`。音楽が小さく始まって、だんだん大きくなり、声が続く。終わったら音が止まる |
| 2 | AWAY では鳴らない | 下の 2 の手順で、iPhone を不在にしてから送る | `HTTP 200` `skipped_away`。音は鳴らない |
| 3 | 再送しても二重に鳴らない | 1 と同じ日付で、もう一度送る | `HTTP 200` `duplicate`。音は鳴らない。`sudo systemctl restart okaeri` のあとに送っても、同じ |
| 4 | 期限切れは鳴らない | 下の 4 を打つ | `HTTP 410` `expired`。音は鳴らない |
| 5 | 帰宅の発声と重ならない | 下の 5 の手順 | 挨拶は、ブリーフが終わってから (約1秒後に) 鳴る。重ならない |
| 6 | Muse から届く | Muse に、テスト用の日付 (`2000-01-10` など) で、音声を1回送ってもらう | Muse の応答が `accepted`。Pi から鳴る |

**1. テスト音声が鳴る**

```bash
python3 -m okaeri --send-test-brief brief-test.mp3 --brief-date 2000-01-01
```

`--send-test-brief` は、`config.toml` のトークンを読んで、Pi 自身の受け口に送ります (トークンをコマンドに書かないので、履歴に残りません)。
鳴り終わったら、ログを見ます。

```bash
python3 -m okaeri --report --hours 1
```

末尾の「朝ブリーフの記録」に、`2000-01-01 のブリーフ: 再生した [played]` が出ます。

音量が合わなければ、`config.toml` の `brief_volume_percent` (大きさ)、`brief_volume_start_percent` (最初の小ささ)、`brief_volume_ramp_sec` (上げる秒数) を変えて、`sudo systemctl restart okaeri` します。帰宅の挨拶の音量 (`volume_percent`) は変わりません。

**2. AWAY では鳴らない**

`config.toml` の `away_threshold_sec` を一時的に `60` にして、再起動します (v1 の受け入れテストと同じやり方です)。

```bash
sudo systemctl restart okaeri
```

iPhone の Wi-Fi をオフにして、2分待ちます。ログに `不在と判定しました` が出たら、送ります。

```bash
python3 -m okaeri --send-test-brief brief-test.mp3 --brief-date 2000-01-02
```

`skipped_away` が返り、鳴りません。そのあと iPhone の Wi-Fi をオンに戻すと、**帰宅の挨拶が1回鳴ります (これは正しい動きです)**。確認が終わったら、`away_threshold_sec` を `1800` に戻して、再起動します。

**3. 再送しても二重に鳴らない**

1 と **同じ日付** で、もう一度送ります。

```bash
python3 -m okaeri --send-test-brief brief-test.mp3 --brief-date 2000-01-01
```

`HTTP 200` と `duplicate` (`previous` が `played`) が返り、鳴りません。サービスを再起動しても、同じです。

```bash
sudo systemctl restart okaeri
```

```bash
python3 -m okaeri --send-test-brief brief-test.mp3 --brief-date 2000-01-01
```

**4. 期限切れは鳴らない**

```bash
python3 -m okaeri --send-test-brief brief-test.mp3 --brief-date 2000-01-04 --brief-expires-in -60
```

`HTTP 410` と `expired` が返り、鳴りません。(`--brief-expires-in` は、有効期限を、今から何秒後にするかです。負の値で、過去になります)

**5. 帰宅の発声と重ならない**

端末を2つ開きます (SSH なら、2つ接続します)。端末 A で、ブリーフを送ります。

```bash
python3 -m okaeri --send-test-brief brief-test.mp3 --brief-date 2000-01-05
```

音楽が鳴り始めて数秒後に、端末 B で、挨拶を鳴らします。

```bash
python3 -m okaeri --test-sound
```

端末 B に `別のプロセスの発声が終わるのを待ちます` と出て、**ブリーフが終わってから約1秒後に** 「おかえりなさい！」が鳴ります。同じ仕組みを、サービスの帰宅検知も使っています (ブリーフの再生中に帰宅検知が起きた場合も、同じように待ちます)。

> 本物の帰宅検知で重なりを再現するのは、現実的ではありません (HOME のブリーフ再生中に、不在 → 帰宅が起きる必要があるため)。
> 重なりを防ぐ部分は、`--test-sound` (別プロセス) と単体テストで確認します。

### 朝ブリーフの記録を見る

`--report` の末尾に、朝ブリーフの結果が、日時付きで出ます。

```bash
python3 -m okaeri --report --hours 48
```

| 結果 | 意味 |
|---|---|
| `played` 再生した | 条件を満たし、最後まで鳴った |
| `skipped_away` AWAY のためスキップ | 在宅判定が AWAY (空き部屋) だったので、鳴らさなかった |
| `expired` 期限切れ | 有効期限が過ぎていた |
| `failed` 再生に失敗 | `mpg123` が無い、スピーカーが鳴らないなど。詳細に理由が出る。同じ日付を送り直せば、再生を試みる |
| `duplicate` 再生済み | 同じ日付の再送。鳴らさなかった |
| `not_ready` 受け付けられない | 起動直後・時計が未同期・別のブリーフを処理中。Muse が60秒後に送り直す |
| `interrupted` 途中で止まった | 再生中に Pi が止まった。聞こえた可能性があるので、再送されても鳴らさない |

ログ (`okaeri.log`、`journalctl -u okaeri`) には、日付・結果・理由だけが残ります。音声の中身 (予定) と、トークンは残りません。

### 困ったとき

| 症状 | 原因と対処 |
|---|---|
| Muse から `401` | トークンが違う。`config.toml` の `brief_token` と、Muse に渡した値を、そろえる (変えたら `sudo systemctl restart okaeri`) |
| Muse から `503` `state_unknown` | Pi の起動直後 (1〜2分)。待てば直る |
| Muse から `503` `clock_not_synced` | Pi の時計が NTP と合っていない。`timedatectl` で `System clock synchronized: yes` になるのを待つ。ずっと直らないときは、ネットワークを確認 (どうしても要らなければ `brief_require_ntp_sync = false`) |
| `curl https://...ts.net/...` が通らない | `tailscale serve status` で、公開されているか確認。管理画面で HTTPS Certificates が有効か確認 |
| 受け付けたのに鳴らない | `--report` で結果を見る。`failed` なら詳細を読む。`mpg123` が入っていなければ `sudo ./scripts/setup_pi.sh` |
| 鳴ったが小さい・大きい | `brief_volume_percent` を調整する |

### 朝ブリーフの制限と注意

- **在宅判定が HOME のときだけ鳴らします。ただし、HOME は「30分以上見えなくなる」まで続きます。** 30分未満の外出中は HOME のままなので、その間に届いたブリーフは、空き部屋で鳴ります。これは v1 の検知方式 (30分ルール) の制約です
- **HTTPS 証明書を有効にすると、`<Pi の名前>.<tailnet 名>.ts.net` が、公開の証明書記録 (Certificate Transparency ログ) に載ります。** 載るのは名前だけで、IP や中身は載りません。ただ、名前は誰でも検索できるので、本名や住所が分かる名前にしないでください (`okaeri-pi` のような名前を勧めます)
- 時刻のずれ: Pi 3 には電池つきの時計が無く、電源投入直後は時刻がずれています。有効期限の判定に時計を使うため、NTP で時計が合うまで (通常は起動後すぐ)、受け付けません。ログの時刻をタイムゾーンに合わせたいときは、`sudo timedatectl set-timezone Asia/Tokyo` にします (有効期限の判定は、タイムゾーンに関係なく正しく動きます)
- 受け口は1つずつしか処理しません。別の日付のブリーフを再生中に届いたものは `503` (`busy`) で断ります

## iPhone からの帰宅通知 (v1.2)

**なぜ要るか。** 共用 Wi-Fi では、iPhone の IP をルーターで固定できません。長く外出すると、貸し出しの期限が切れて、戻ったときに別の IP になることがあります
(2026-12-19: 約4時間の外出のあと、IP が変わっていて、喋りませんでした)。`phone_ip` への ping は、古い IP には誰も答えないので、「ずっと不在」に見えます。

**仕組み。** iPhone が家の Wi-Fi に入ったとき、iPhone のショートカットが Pi に「帰ったよ」と知らせます (IP は関係ありません)。
通信は、朝ブリーフと同じ道 (Tailscale の HTTPS → Pi の中の受け口) を通ります。ping による検知は、そのまま残ります。

| Pi が思っている状態 | iPhone から通知が来たとき |
|---|---|
| 不在 (AWAY) | 帰宅として確定し、**1回だけ**喋る。在宅 (HOME) に戻す |
| 在宅 (HOME) | **何もしない** (すでに在宅。ping が先に気づいたときも、二重に喋らない) |
| 起動直後で、まだ決まっていない | 何もしない (再起動で誤って喋らないため) |

通知が重なって来ても、喋るのは1回です。トークンが違えば `401` で、喋りません。

**iPhone の IP の自動更新。** 通知には、iPhone が **いまの IP** を添えます。Pi はそれを確かめて、ping の相手を直します (`phone_ip` を手で直さなくてよくなります)。
IP の更新は、帰宅の判断とは別です。**在宅中の通知でも、起動直後でも、更新します** (喋るかどうかには関係しません)。

- 使うのは、Pi と同じ LAN にある私設の IPv4 アドレスだけです。Pi 自身・ルーター・LAN の先頭と末尾のアドレス、公開アドレス、IPv6 は使いません。
  使わなかったときも、帰宅の通知は止めません (ログに `iPhone から届いた IP は使いません (理由: ...)` が出ます)
- 直した値は `phone_ip.state` に残り、再起動しても使われます (`.gitignore` 済み。保存先は `phone_ip_state_file` で変えられます。空にすると保存しません)
- **`config.toml` の `phone_ip` を手で書き換えたら、そちらが勝ちます。** 自動で直した値は、書き換える前の `phone_ip` を前提にしているので、食い違ったときは捨てます

**IP が変わっても MAC で探し直します (v1.6)。** 通知の IP が使えなかったとき (ショートカットが
Tailscale 側のアドレスを返した場合など) や、在宅中に IP だけ変わったときでも大丈夫なように、
ping が通っている間に iPhone の MAC アドレスを学習しておき、ping が届かなくなったら
その MAC を持つ端末を LAN の中で探して、ping の相手を直します。追加の設定は要りません
(iPhone の「プライベートWi-Fiアドレス」がオフか固定であることが前提です)。
止めたいときは `rediscovery_enabled = false` にします。詳しくは [SPEC.md](SPEC.md) の17章。

### 設置手順

前提: 朝ブリーフの手順 1〜5 (Tailscale に参加・HTTPS 証明書・`tailscale serve`) が済んでいること。朝ブリーフを使わない (`brief_enabled = false` のまま) でも、この機能は使えます。

#### 1. iPhone を、同じ tailnet に参加させる

iPhone に Tailscale アプリを入れ、Pi と同じアカウントでログインして、VPN をオンにします。
**iPhone が家の Wi-Fi に入った時点で、Tailscale がオンになっている必要があります。** オフだと、通知が届きません (その場合は、ping による検知にまかせることになります)。

#### 2. トークンを作って、Pi の設定に書く

Pi の `okaeri-robot` フォルダで、トークンを作ります。

```bash
python3 -m okaeri --gen-token
```

出てきた文字列を、`config.toml` の `arrive_token = "..."` に書きます (`brief_token` とは別の値にします。同じだと起動しません)。チャットや GitHub には貼らないでください。

#### 3. サービスを再起動して、受け口を確かめる

```bash
sudo systemctl restart okaeri
```

```bash
journalctl -u okaeri -n 20 --no-pager
```

`受け口を始めました (127.0.0.1:8787。...)` が出れば成功です。`始められません` が出たら、ポートが他で使われています ([朝ブリーフ](#4-サービスを再起動して受け口を確かめる)の手順 4 と同じです)。

#### 4. Pi の中から、通知を試す

在宅のときに、Pi の `okaeri-robot` フォルダで打ちます。トークンは、`config.toml` から読むので、打つ必要はありません。

```bash
curl -s -X POST -H "Authorization: Bearer $(grep '^arrive_token' config.toml | cut -d'"' -f2)" http://127.0.0.1:8787/okaeri/v1/arrived
```

家にいて Pi も「在宅」と思っていれば、`{"status": "ignored", "reason": "already_home"}` と返り、**喋りません**。これが正しい結果です。
`unauthorized` なら、トークンが `config.toml` に書けていません。

#### 5. ACL (Tailscale の許可) を確かめる

E (初期の全許可規則を消す) をまだしていなければ、何もしなくて届きます。
E を済ませた場合は、足した規則 `{ "src": ["autogroup:member"], "dst": ["tag:okaeri-pi"], "ip": ["*"] }` が、iPhone (自分のアカウントの端末) にも効きます。
絞るなら、`"ip": ["tcp:443"]` にします。

#### 6. iPhone で、ショートカットのオートメーションを作る

iOS のバージョンで、画面の名前が少し違うことがあります。

1. 「ショートカット」アプリ → 「オートメーション」 → 新規作成 → 「Wi-Fi」
2. 自宅の Wi-Fi を選ぶ。**「接続したとき」だけ** にする (「接続解除」は外す)
3. 「すぐに実行」を選ぶ (「実行前に確認」だと、画面で承認するまで止まります)
4. 最初のアクションに「IP アドレスを取得」(Get IP Address) を追加して、種類を **ローカル**、形式を **IPv4** にする
5. 次のアクションに「URL の内容を取得」を追加して、次のように設定する
   - URL: `https://<Pi の名前>.<tailnet 名>.ts.net/okaeri/v1/arrived`
   - 方法: `POST`
   - ヘッダ: `Authorization` = `Bearer ` + トークン (`Bearer` のあとに半角スペース1つ)
   - 本文を要求: **JSON** にして、フィールドを1つ足す。キーは `phone_ip` (小文字・アンダースコア)、種類は「テキスト」、値は **前のアクションの「IPアドレス」** (変数として選ぶ)
6. 保存する。**このショートカットにはトークンが入っているので、人に共有しないでください。**

IP を添えるアクションを足さなくても、帰宅の通知は動きます (その場合、IP の自動更新だけがありません)。
IP が正しく送れているかは、ショートカットを手で実行して、Pi のログの `phone_ip=` で見ます。`unchanged` (すでに合っている)・`updated` (直した) なら成功、
`none` なら IP が届いていません (手順 4・5 を見直す)、`rejected` なら使えない値が届いています (ログに理由が出ます)。

トークンを iPhone に移すときは、Pi の画面を見ながら手で打つより、コピーするほうが安全です (全角や、`l` と `1` の見間違いで、`401` になりやすいため)。

### 受け入れテスト

「IP が変わって、ping が見失った」状況を、わざと作って試します。

1. Pi の `config.toml` の `phone_ip` を、**どの端末にも使われていないアドレス** `192.0.2.1` に書き換えて、`sudo systemctl restart okaeri` (元の値は、メモしておく)
2. 約1分待って、`journalctl -u okaeri -n 20 --no-pager` に `初期状態: AWAY (不在)。喋りません` が出るのを確かめる
3. iPhone の Wi-Fi をオフ → オンにして、自宅 Wi-Fi に入り直す
4. **「おかえりなさい！」が1回だけ** 鳴る。ログに `帰宅を検知しました (iPhone からの通知)` と `iPhone からの帰宅通知: greeted (arrived) phone_ip=updated` が出る。
   IP を添えるようにしてあれば、`phone_ip を更新しました (192.0.2.1 → <iPhone のいまの IP>)` も出る (自動更新の確認)
5. もう一度 Wi-Fi をオフ → オンにする。**今度は鳴らない**。ログに `ignored (already_home) phone_ip=unchanged` が出る
6. `config.toml` の `phone_ip` を元の値に戻して、`sudo systemctl restart okaeri`。
   (自動更新を試したあとでも、`config.toml` を書き換えると、そちらが勝つので、元に戻ります)

うまくいかないときは、iPhone でショートカットを手で実行して、Pi のログに `受け口: 認証に失敗しました` が出るかを見ます。
出なければ、iPhone から Pi に届いていません (Tailscale がオフ、`tailscale serve` が止まっている、ACL)。出れば、トークンの打ち間違いです。

### 制限と注意

- **iPhone の画面の上に VPN の表示が出続けるのは、正常です** (Tailscale。オンのままにしておく必要があります)。ふだんのインターネットは、これまでどおりです。
  ただし、Tailscale アプリで「出口ノード」を選んでいると、通信がすべて Pi 経由になるので、選ばないでください

- **IP が、Wi-Fi に入り直さないまま変わると、次に入り直すまで ping が見失います。** そのあいだに30分たつと、Pi は「不在」と思い込みます (朝ブリーフが鳴らなくなる・在宅のまま Wi-Fi に入り直すと誤って1回喋る)。
  iPhone が Wi-Fi に入るたびに IP が直るので、起きるのは、つながったまま貸し出しの更新で IP が変わったときだけです。**IP を添えていない**ショートカットのままだと、`phone_ip` を手で直すまで続きます
- iPhone から通知が届くのは、Tailscale がオンのときだけです。届かなければ、ping による検知 (`phone_ip` が合っているとき) にまかせます
- Wi-Fi に入った時点で喋ります。家の近くで Wi-Fi の電波を拾えば、玄関に着く少し前に喋ることがあります (ping による検知も同じです)
- 通知に添える IP は、Pi と同じ LAN の私設アドレスだけを使います。LAN が分からないとき (`ip` コマンドが使えない) は、更新しません

## 音楽の自動再生 (v1.4) と音楽管理 (v1.5)

帰宅判定で挨拶を喋ったあと、約2秒あけてプレイリストの音楽がフェードインで始まります。
前回の続きから再生し、アルバムの末尾で先頭に戻ります。不在判定 (30分) で止まります。

- 朝ブリーフ・帰宅挨拶の間は音楽を一時停止し、終わったら自動再開します (発声が最優先。
  音楽が原因でブリーフや挨拶が鳴らずに消えることはありません)
- 音量は音楽専用 (`music_volume_percent`)。挨拶・ブリーフの音量設定は変えません
- 再起動時に在宅でも、音楽は勝手に始めません (次の帰宅から)
- 深夜の帰宅でも、時間帯制限なく同じ音量で流します

設定は `config.toml` の「音楽の自動再生 (v1.4) / 音楽管理 (v1.5)」の項目です。
曲とプレイリスト (m3u) は Pi の中に置き、リポジトリには入れません。
`music_library_dir` の各サブフォルダに `playlist.m3u` を置くと1アルバムとして扱われ、
`album.json` (`{"title": "...", "artist": "..."}`) があれば表示名に使います。
`music_playlist` は初期の既定アルバムです。

Muse の音楽管理スペースからは、再生・一時停止・停止・前後の曲、曲の直接選択、
アルバム切替、帰宅時の既定アルバム、音量、帰宅時自動再生のオン・オフ、
モノラル再生（左右チャンネルを混ぜる）のオン・オフを操作できます。
モノラル設定は状態ファイルに残り、再生中でも位置を保ってすぐ切り替わります。
スペースは Tailscale 経由で Pi の音楽 API (`/okaeri/v1/music/...`) を呼びます。
初回に認証できない場合は、Pi で次を実行して出た8桁コードをスペースへ入力します。

PC のブラウザでは、スペースからの通信がブラウザのローカルネットワーク制限で
止まることがあります。その場合は Pi 自身が出す操作ページを使ってください。
tailnet の端末のブラウザで、Pi の MagicDNS 名の `/music` を開きます
(例: `https://<Pi の名前>.<tailnet 名>.ts.net/music`)。操作はスペースと同等で、
ブックマークしておくと次からそのまま開けます。ルート (`/`) を開いても
`/music` へ案内されます。

```bash
python3 -m okaeri --music-pair-code  # 10分有効。コードは人に見せない
```

手動操作は CLI でも行えます (常駐サービスへ制御ファイル経由で指示します)。

```bash
python3 -m okaeri --music play    # 再生 (手動停止の解除も兼ねる)
python3 -m okaeri --music pause   # 一時停止 (位置を保存)
python3 -m okaeri --music stop    # 停止。次の帰宅まで自動再生しない
python3 -m okaeri --music next    # 次の曲
python3 -m okaeri --music previous # 前の曲 (3秒以上進んでいたら曲の頭へ)
python3 -m okaeri --music mono    # モノラル再生オン
python3 -m okaeri --music stereo  # モノラル再生オフ (ステレオ)
python3 -m okaeri --music status  # 状態 (曲名・位置・再生中か)
```

## 制限と注意

- **状態の保存が無い最初の起動** (このバージョンに更新した直後の再起動など) は、従来どおり、起動後の観測で初期状態を決めます。眠った iPhone が60秒以上応答しないと、在宅のまま「帰宅」と喋ることがあります。
  更新の再起動は、**iPhone の画面を点けて、使っているとき**に行ってください (すぐ応答するので、起きません)。2回目以降の再起動は、前回の状態を引き継ぐので、起きません
- 状態は `okaeri.state` (`.gitignore` 済み) に残ります。消すと、次の起動は従来どおりです。`config.toml` の `home_state_file = ""` で、保存を止められます
- **iPhone の IP が変わると、ping では検知できなくなります (v1.2 の通知を設定すれば、帰宅は拾えます)。** 共用回線などでルーターの DHCP 予約ができない場合、IP は固定されません。`--probe` が `ABSENT` になったら、iPhone の「IPアドレス」を確認して、`config.toml` の `phone_ip` を書き換えてください。
- iPhone を使わずに長く置くと、Wi-Fi から切れることがあります。30分以上切れたまま戻ると、帰宅と判定して喋ります。実機では、充電せずに放置した iPhone が、10分以上見えなくなることがありました ([SPEC.md](SPEC.md) の10章)。
- 共用 Wi-Fi が端末どうしの通信を遮断している (AP分離) と、Pi から iPhone に届きません。`--probe` で確認できます。
- 他の人の iPhone や、同じ IP を取った別の端末が、`phone_ip` に応答すると、誤って在宅と判定します。

## 開発

```bash
python3 -m unittest discover -s tests -t .
```

- `okaeri/tracker.py`: 在不在の状態遷移 (時刻と観測だけで動く)
- `okaeri/detector.py`: `ping` による観測 (PRESENT / ABSENT / UNKNOWN)
- `okaeri/speaker.py`: 音声の再生 (音声ファイル (mp3 / wav) → 読み上げの順)。`SpeechGate` で、発声を1つずつに直列化する
- `okaeri/brief.py`: 朝ブリーフ (v1.1) の受け付けと再生の判断 (HOME・期限・再生済み・音量ランプ)。HTTP を知らない
- `okaeri/receiver.py`: 朝ブリーフ・帰宅通知・音楽管理の受け口 (127.0.0.1 だけで待ち受ける HTTP)
- `okaeri/music.py`: 音楽の自動再生と管理 (v1.4/v1.5)。アルバム一覧・再生位置保存・発声優先の一時停止・CLI/API 連携・ペアリング
- `okaeri/music_ui.py`: Pi 自身が出す音楽操作ページ (v1.7)。外部リソースなしの埋め込み HTML
- `okaeri/app.py`: 監視ループ。帰宅時の処理は `on_arrive_home()` にまとめてあり、v2 の赤外線操作はここに足します
