"""Pi 自身が出す音楽操作ページ (v1.7)。

Muse スペースから Pi の音楽 API を呼ぶ形は、PC のブラウザの
ローカルネットワーク制限 (Local Network Access) で止まることがある。
このページは Pi と同じオリジンから配信されるので、CORS も
ローカルネットワーク制限も受けず、tailnet の端末のブラウザでそのまま使える。
外部リソースは一切読まない (CSS / JS はこのファイルに埋め込み)。
曲名・アルバム名は textContent で入れる (HTML として解釈させない)。
"""

MUSIC_UI_HTML = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>おかえりロボ 音楽</title>
<style>
  :root { color-scheme: light dark; }
  * { box-sizing: border-box; }
  body {
    font-family: system-ui, -apple-system, "Hiragino Sans", "Noto Sans JP", sans-serif;
    margin: 0; padding: 16px; line-height: 1.5;
    background: Canvas; color: CanvasText;
  }
  main { max-width: 760px; margin: 0 auto; }
  h1 { font-size: 1.3rem; margin: 0 0 12px; }
  h2 { font-size: 1.05rem; margin: 24px 0 8px; }
  .card {
    border: 1px solid color-mix(in srgb, CanvasText 25%, transparent);
    border-radius: 12px; padding: 16px; margin-bottom: 16px;
  }
  #track-title { font-size: 1.15rem; font-weight: 700; overflow-wrap: anywhere; }
  #album-title, #state-line { opacity: .75; overflow-wrap: anywhere; }
  #progress-wrap {
    height: 8px; border-radius: 4px; margin: 12px 0 4px;
    background: color-mix(in srgb, CanvasText 18%, transparent); overflow: hidden;
  }
  #progress { height: 100%; width: 0%; background: AccentColor; }
  #time-line { font-variant-numeric: tabular-nums; opacity: .75; }
  .controls { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
  button {
    font: inherit; padding: 10px 16px; border-radius: 10px; cursor: pointer;
    border: 1px solid color-mix(in srgb, CanvasText 35%, transparent);
    background: ButtonFace; color: ButtonText;
  }
  button:disabled { opacity: .5; cursor: default; }
  button.primary { background: AccentColor; color: AccentColorText; border-color: transparent; }
  .row { display: flex; align-items: center; gap: 12px; margin-top: 14px; flex-wrap: wrap; }
  .row label { min-width: 7em; }
  input[type="range"] { flex: 1; min-width: 160px; }
  .toggles { display: flex; gap: 24px; flex-wrap: wrap; margin-top: 14px; }
  .toggles label { display: flex; align-items: center; gap: 8px; cursor: pointer; }
  input[type="checkbox"] { width: 20px; height: 20px; }
  #error {
    display: none; border: 1px solid #c0392b; color: #c0392b;
    border-radius: 12px; padding: 12px 16px; margin-bottom: 16px;
  }
  #error.show { display: block; }
  ul.plain { list-style: none; margin: 0; padding: 0; }
  ul.plain li { margin-bottom: 8px; }
  .album-btn, .track-btn {
    width: 100%; text-align: left; display: flex; gap: 8px;
    align-items: baseline; justify-content: space-between;
  }
  .album-btn .meta, .track-btn .meta { opacity: .7; font-size: .9em; white-space: nowrap; }
  .album-btn .name, .track-btn .name { overflow-wrap: anywhere; }
  .current { outline: 2px solid AccentColor; }
  .badge {
    font-size: .8em; border: 1px solid AccentColor; color: AccentColor;
    border-radius: 999px; padding: 0 8px; white-space: nowrap;
  }
  .album-line { display: flex; gap: 8px; }
  .album-line .album-btn { flex: 1; }
  .default-btn { white-space: nowrap; }
</style>
</head>
<body>
<main>
  <h1>おかえりロボ 音楽</h1>

  <div id="error" role="alert">
    <div id="error-text"></div>
    <div class="controls"><button id="retry" type="button">もう一度つなぐ</button></div>
  </div>

  <section class="card" aria-label="再生中">
    <div id="track-title">読み込み中…</div>
    <div id="album-title"></div>
    <div id="state-line"></div>
    <div id="progress-wrap"><div id="progress"></div></div>
    <div id="time-line">--:-- / --:--</div>
    <div class="controls">
      <button id="prev" type="button">⏮ 前の曲</button>
      <button id="play-pause" type="button" class="primary">再生</button>
      <button id="stop" type="button">停止</button>
      <button id="next" type="button">次の曲 ⏭</button>
    </div>
    <div class="row">
      <label for="volume">音量 <span id="volume-value">--</span></label>
      <input id="volume" type="range" min="0" max="100" step="1" value="80">
    </div>
    <div class="toggles">
      <label><input id="autoplay" type="checkbox"> 帰宅時に自動再生</label>
      <label><input id="mono" type="checkbox"> モノラル再生</label>
    </div>
  </section>

  <h2>アルバム</h2>
  <ul id="albums" class="plain"></ul>

  <h2 id="tracks-heading">曲</h2>
  <ul id="tracks" class="plain"></ul>
</main>

<script>
"use strict";
const API = "/okaeri/v1/music";
let status = null;
let library = null;
let statusAt = 0;        // status を受け取った時刻 (位置の補間用)
let volumeTouched = false;

const $ = (id) => document.getElementById(id);

function fmt(sec) {
  if (!isFinite(sec) || sec < 0) return "--:--";
  sec = Math.floor(sec);
  const m = Math.floor(sec / 60), s = sec % 60;
  return m + ":" + String(s).padStart(2, "0");
}

async function api(path, options) {
  const res = await fetch(API + path, Object.assign({
    headers: { "X-Okaeri-Music": "1", "Content-Type": "application/json" },
    cache: "no-store",
  }, options || {}));
  let body = null;
  try { body = await res.json(); } catch (e) { /* JSON でない応答 */ }
  if (!res.ok) {
    const msg = (body && body.message) || ("HTTP " + res.status);
    throw new Error(msg);
  }
  return body;
}

function showError(err) {
  $("error-text").textContent =
    "おかえりロボにつながりませんでした。Tailscale がオンか確認してね。詳細: " +
    (err && err.message ? err.message : String(err));
  $("error").classList.add("show");
}
function clearError() { $("error").classList.remove("show"); }

async function command(action, params) {
  try {
    const body = await api("/command", {
      method: "POST",
      body: JSON.stringify({ action: action, params: params || {} }),
    });
    clearError();
    applyStatus(body);
    if (action === "select_album" || action === "set_default_album") renderAlbums();
  } catch (err) {
    showError(err);
  }
}

function currentAlbum() {
  if (!library || !status) return null;
  return library.albums.find((a) => a.id === status.album_id) || null;
}

function applyStatus(body) {
  status = body;
  statusAt = Date.now();
  renderStatus();
  renderTracks();
  renderAlbumsCurrent();
}

function renderStatus() {
  if (!status) return;
  const album = currentAlbum();
  $("track-title").textContent = status.track_title || status.track || "(曲なし)";
  $("album-title").textContent = album
    ? album.title + (album.artist ? " — " + album.artist : "")
    : (status.album_id || "");
  const bits = [];
  bits.push(status.playing ? "再生中" : "停止中");
  if (status.manual_stop) bits.push("手動停止中 (次の帰宅まで自動再生しません)");
  bits.push(status.home ? "在宅" : "不在");
  $("state-line").textContent = bits.join(" ・ ");
  $("play-pause").textContent = status.playing ? "一時停止" : "再生";
  if (!volumeTouched) {
    $("volume").value = status.volume_percent;
    $("volume-value").textContent = status.volume_percent;
  }
  $("autoplay").checked = !!status.autoplay_enabled;
  $("mono").checked = !!status.mono_enabled;
  renderProgress();
}

function renderProgress() {
  if (!status) return;
  let pos = status.position_sec || 0;
  if (status.playing) pos += (Date.now() - statusAt) / 1000;
  const dur = status.duration_sec || 0;
  if (dur > 0) pos = Math.min(pos, dur);
  $("progress").style.width = dur > 0 ? (pos / dur * 100) + "%" : "0%";
  $("time-line").textContent = fmt(pos) + " / " + fmt(dur);
}

function renderAlbums() {
  const ul = $("albums");
  ul.textContent = "";
  if (!library) return;
  for (const album of library.albums) {
    const li = document.createElement("li");
    li.className = "album-line";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "album-btn";
    btn.dataset.albumId = album.id;
    const name = document.createElement("span");
    name.className = "name";
    name.textContent = album.title + (album.artist ? " — " + album.artist : "");
    const meta = document.createElement("span");
    meta.className = "meta";
    meta.textContent = album.tracks.length + "曲";
    btn.append(name, meta);
    btn.addEventListener("click", () =>
      command("select_album", { album_id: album.id, play: true }));
    const def = document.createElement("button");
    def.type = "button";
    def.className = "default-btn";
    def.dataset.defaultFor = album.id;
    def.addEventListener("click", () =>
      command("set_default_album", { album_id: album.id }));
    li.append(btn, def);
    ul.appendChild(li);
  }
  renderAlbumsCurrent();
}

function renderAlbumsCurrent() {
  if (!status) return;
  document.querySelectorAll(".album-btn").forEach((btn) => {
    btn.classList.toggle("current", btn.dataset.albumId === status.album_id);
  });
  document.querySelectorAll(".default-btn").forEach((btn) => {
    const isDefault = btn.dataset.defaultFor === status.default_album_id;
    btn.textContent = isDefault ? "帰宅時の既定" : "既定にする";
    btn.disabled = isDefault;
  });
}

function renderTracks() {
  const album = currentAlbum();
  const ul = $("tracks");
  ul.textContent = "";
  $("tracks-heading").textContent = album ? "曲 — " + album.title : "曲";
  if (!album) return;
  for (const track of album.tracks) {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "track-btn" +
      (status && track.index === status.index ? " current" : "");
    const name = document.createElement("span");
    name.className = "name";
    name.textContent = (track.index + 1) + ". " + track.title;
    const meta = document.createElement("span");
    meta.className = "meta";
    meta.textContent = fmt(track.duration_sec);
    btn.append(name, meta);
    btn.addEventListener("click", () =>
      command("select_track", { index: track.index, play: true }));
    li.appendChild(btn);
    ul.appendChild(li);
  }
}

async function loadLibrary() {
  library = await api("/library");
  renderAlbums();
  if (library.status) applyStatus(library.status);
}

async function refresh() {
  try {
    const body = await api("/status");
    clearError();
    if (!library) await loadLibrary();
    applyStatus(body);
  } catch (err) {
    showError(err);
  }
}

$("play-pause").addEventListener("click", () =>
  command(status && status.playing ? "pause" : "play"));
$("stop").addEventListener("click", () => command("stop"));
$("next").addEventListener("click", () => command("next"));
$("prev").addEventListener("click", () => command("previous"));
$("retry").addEventListener("click", async () => {
  try { await loadLibrary(); clearError(); } catch (err) { showError(err); }
  refresh();
});
$("volume").addEventListener("input", (e) => {
  volumeTouched = true;
  $("volume-value").textContent = e.target.value;
});
$("volume").addEventListener("change", (e) => {
  volumeTouched = false;
  command("set_volume", { volume_percent: Number(e.target.value) });
});
$("autoplay").addEventListener("change", (e) =>
  command("set_autoplay", { autoplay_enabled: e.target.checked }));
$("mono").addEventListener("change", (e) =>
  command("set_mono", { mono_enabled: e.target.checked }));

refresh();
setInterval(refresh, 3000);
setInterval(renderProgress, 500);
</script>
</body>
</html>
"""
