"""音楽管理 (v1.5) のテスト。アルバム切替・設定保存・HTTP API・ペアリング。"""

from __future__ import annotations

import http.client
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from okaeri.config import Config
from okaeri.music import MusicPlayer
from okaeri.receiver import BriefServer, make_handler, origin_allowed


class FakeProc:
    def __init__(self, cmd):
        self.cmd = cmd
        self._rc = None

    def wait(self, timeout=None):
        deadline = time.time() + (timeout if timeout is not None else 5)
        while self._rc is None and time.time() < deadline:
            time.sleep(0.01)
        if self._rc is None and timeout is not None:
            raise subprocess.TimeoutExpired(self.cmd, timeout)
        return self._rc

    def terminate(self):
        self._rc = -15

    def kill(self):
        self._rc = -9


class MusicApiTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.library = base / "music"
        self._make_album(
            "bill-evans", "Bill Evans Trio - Portrait In Jazz", "Bill Evans Trio",
            [("01_a.mp3", "Bill Evans Trio - A", 100), ("02_b.mp3", "Bill Evans Trio - B", 120)],
        )
        self._make_album(
            "max-roach", "Max Roach - Parisian Sketches", "Max Roach",
            [("01_c.mp3", "Max Roach - C", 90)],
        )
        self.cfg = Config(
            phone_ip="192.168.1.50",
            music_enabled=True,
            music_playlist=str(self.library / "bill-evans" / "playlist.m3u"),
            music_library_dir=str(self.library),
            music_volume_percent=80,
            music_fade_sec=0,
            music_state_file=str(base / "music.state.json"),
            music_control_file=str(base / "music.control.json"),
            music_status_file=str(base / "music.status.json"),
            music_auth_file=str(base / "music.auth.json"),
        )
        self.procs: list[FakeProc] = []
        self.volumes: list[str] = []
        self.now = [1000.0]

    def tearDown(self):
        self.tmp.cleanup()

    def _make_album(self, album_id, title, artist, tracks):
        album_dir = self.library / album_id
        album_dir.mkdir(parents=True)
        lines = ["#EXTM3U"]
        for file_name, track_title, duration in tracks:
            (album_dir / file_name).write_bytes(b"fake")
            lines.append(f"#EXTINF:{duration},{track_title}")
            lines.append(file_name)
        (album_dir / "playlist.m3u").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (album_dir / "album.json").write_text(
            json.dumps({"title": title, "artist": artist}), encoding="utf-8"
        )

    def make_player(self) -> MusicPlayer:
        def popen(cmd, **kw):
            proc = FakeProc(cmd)
            self.procs.append(proc)
            return proc

        def run(cmd, **kw):
            self.volumes.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0)

        return MusicPlayer(
            self.cfg, run=run, popen=popen,
            clock=lambda: self.now[0], sleep=lambda s: None,
        )


class LibraryTest(MusicApiTestBase):
    def test_library_lists_albums_tracks_and_status(self):
        player = self.make_player()
        library = player.library()
        self.assertEqual([a["id"] for a in library["albums"]], ["bill-evans", "max-roach"])
        self.assertEqual(library["albums"][0]["title"], "Bill Evans Trio - Portrait In Jazz")
        self.assertEqual(library["albums"][0]["tracks"][1]["title"], "Bill Evans Trio - B")
        self.assertEqual(library["albums"][0]["tracks"][1]["duration_sec"], 120.0)
        self.assertEqual(library["status"]["album_id"], "bill-evans")
        self.assertEqual(library["status"]["default_album_id"], "bill-evans")

    def test_select_album_track_previous_volume_and_autoplay(self):
        player = self.make_player()
        status = player.command("select_album", {"album_id": "max-roach"})
        self.assertTrue(status["playing"])
        self.assertEqual(status["album_id"], "max-roach")
        self.assertEqual(status["default_album_id"], "bill-evans")
        status = player.command("set_default_album", {"album_id": "max-roach"})
        self.assertEqual(status["default_album_id"], "max-roach")
        status = player.command("set_volume", {"volume_percent": 55})
        self.assertEqual(status["volume_percent"], 55)
        self.assertIn("55%", self.volumes)
        status = player.command("set_autoplay", {"autoplay_enabled": False})
        self.assertFalse(status["autoplay_enabled"])
        player.shutdown()

        player2 = self.make_player()
        self.assertEqual(player2.status()["album_id"], "max-roach")
        self.assertEqual(player2.status()["default_album_id"], "max-roach")
        self.assertEqual(player2.status()["volume_percent"], 55)
        self.assertFalse(player2.status()["autoplay_enabled"])

    def test_mono_toggle_restarts_playback_and_persists(self):
        player = self.make_player()
        player.command("play")
        self.assertNotIn("-m", self.procs[-1].cmd)
        self.now[0] += 10
        status = player.command("set_mono", {"mono_enabled": True})
        self.assertTrue(status["mono_enabled"])
        self.assertTrue(status["playing"])
        self.assertIn("-m", self.procs[-1].cmd)
        self.assertGreaterEqual(status["position_sec"], 10.0)
        status = player.command("set_mono", {"mono_enabled": False})
        self.assertFalse(status["mono_enabled"])
        self.assertNotIn("-m", self.procs[-1].cmd)
        player.command("set_mono", {"mono_enabled": True})
        player.shutdown()

        player2 = self.make_player()
        self.assertTrue(player2.status()["mono_enabled"])
        with self.assertRaises(ValueError):
            player2.command("set_mono", {"mono_enabled": "yes"})

    def test_select_track_and_previous_restarts_current_after_3_sec(self):
        player = self.make_player()
        player.command("select_track", {"index": 1})
        self.assertEqual(player.status()["index"], 1)
        self.now[0] += 10
        player.command("previous")
        self.assertEqual(player.status()["index"], 1)
        self.assertEqual(player.status()["position_sec"], 0.0)
        player.command("previous")
        self.assertEqual(player.status()["index"], 0)
        player.shutdown()

    def test_start_auto_switches_to_default_and_respects_autoplay_off(self):
        player = self.make_player()
        player.command("select_album", {"album_id": "max-roach", "play": False})
        player.command("set_autoplay", {"autoplay_enabled": False})
        self.assertFalse(player.start_auto())
        self.assertFalse(player.status()["playing"])
        player.command("set_autoplay", {"autoplay_enabled": True})
        self.assertTrue(player.start_auto())
        self.assertEqual(player.status()["album_id"], "bill-evans")
        self.assertTrue(player.status()["playing"])
        player.shutdown()

    def test_invalid_command_values_raise(self):
        player = self.make_player()
        with self.assertRaises(ValueError):
            player.command("select_album", {"album_id": "../secret"})
        with self.assertRaises(ValueError):
            player.command("set_volume", {"volume_percent": 101})
        with self.assertRaises(ValueError):
            player.command("unknown")


class PairingTest(MusicApiTestBase):
    def test_pairing_code_issues_token_once(self):
        player = self.make_player()
        code = player.create_pairing_code()
        self.assertEqual(len(code), 8)
        self.assertIsNone(player.pair("00000000" if code != "00000000" else "11111111"))
        token = player.pair(code)
        self.assertTrue(token)
        self.assertTrue(player.verify_token(token))
        self.assertIsNone(player.pair(code))  # コードは1回だけ


class ReceiverMusicTest(MusicApiTestBase):
    def setUp(self):
        super().setUp()
        self.player = self.make_player()
        handler = make_handler(
            None,
            "brief-token-for-test-0123456789abcdef",
            1024,
            music=self.player,
            music_allowed_origins="https://muse.ai,https://*.muse.ai",
        )
        self.server = BriefServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.player.shutdown()
        super().tearDown()

    def req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        data = json.dumps(body).encode() if body is not None else None
        all_headers = {"Content-Type": "application/json"}
        all_headers.update(headers or {})
        conn.request(method, path, body=data, headers=all_headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw) if raw else {}, dict(resp.getheaders())

    def req_raw(self, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, raw.decode("utf-8", errors="replace"), dict(resp.getheaders())

    def test_origin_allowed_patterns(self):
        allowed = "https://muse.ai,https://*.muse.ai"
        self.assertTrue(origin_allowed("https://muse.ai", allowed))
        self.assertTrue(origin_allowed("https://space.muse.ai", allowed))
        self.assertFalse(origin_allowed("https://evil.example", allowed))
        self.assertFalse(origin_allowed("https://muse.ai.evil.example", allowed))
        self.assertTrue(origin_allowed(
            "hatch-spaces://space-id.metaaivm.com",
            "hatch-spaces://space-id.metaaivm.com",
        ))

    def test_status_requires_auth_and_allows_tailnet_identity(self):
        status, _, _ = self.req("GET", "/okaeri/v1/music/status")
        self.assertEqual(status, 401)
        status, body, headers = self.req(
            "GET", "/okaeri/v1/music/status",
            headers={"Origin": "https://muse.ai", "Tailscale-User-Login": "user@example.com"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["album_id"], "bill-evans")
        self.assertEqual(headers["Access-Control-Allow-Origin"], "https://muse.ai")

    def test_command_requires_custom_header_for_browser(self):
        headers = {"Origin": "https://muse.ai", "Tailscale-User-Login": "user@example.com"}
        status, _, _ = self.req(
            "POST", "/okaeri/v1/music/command", {"action": "set_volume", "params": {"volume_percent": 40}},
            headers=headers,
        )
        self.assertEqual(status, 401)
        status, body, _ = self.req(
            "POST", "/okaeri/v1/music/command", {"action": "set_volume", "params": {"volume_percent": 40}},
            headers={**headers, "X-Okaeri-Music": "1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["volume_percent"], 40)

    def test_brief_token_can_read_and_command(self):
        headers = {"Authorization": "Bearer brief-token-for-test-0123456789abcdef"}
        status, body, _ = self.req("GET", "/okaeri/v1/music/library", headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(len(body["albums"]), 2)
        status, body, _ = self.req(
            "POST", "/okaeri/v1/music/command",
            {"action": "select_album", "params": {"album_id": "max-roach", "play": False}},
            headers=headers,
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["album_id"], "max-roach")

    def test_music_ui_page_and_root_redirect(self):
        status, html, headers = self.req_raw("GET", "/music")
        self.assertEqual(status, 200)
        self.assertIn("おかえりロボ 音楽", html)
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
        # 外部リソースを読まない (Pi 配信のみ)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        status, _, headers = self.req_raw("GET", "/")
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/music")

    def test_same_origin_page_can_read_and_command(self):
        # Pi 自身の操作ページ: Origin のホストが Host と一致する
        origin = f"http://127.0.0.1:{self.port}"
        headers = {"Origin": origin, "Tailscale-User-Login": "user@example.com"}
        status, body, _ = self.req("GET", "/okaeri/v1/music/status", headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(body["album_id"], "bill-evans")
        # 同一オリジンでも POST にはカスタムヘッダが要る (CSRF 対策)
        status, _, _ = self.req(
            "POST", "/okaeri/v1/music/command",
            {"action": "set_volume", "params": {"volume_percent": 41}},
            headers=headers,
        )
        self.assertEqual(status, 401)
        status, body, _ = self.req(
            "POST", "/okaeri/v1/music/command",
            {"action": "set_volume", "params": {"volume_percent": 41}},
            headers={**headers, "X-Okaeri-Music": "1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["volume_percent"], 41)

    def test_same_origin_needs_tailnet_identity(self):
        origin = f"http://127.0.0.1:{self.port}"
        status, _, _ = self.req(
            "GET", "/okaeri/v1/music/status", headers={"Origin": origin},
        )
        self.assertEqual(status, 401)
        # Sec-Fetch-Site だけでも、本人情報が無ければ通らない
        status, _, _ = self.req(
            "GET", "/okaeri/v1/music/status",
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(status, 401)

    def test_same_origin_via_sec_fetch_site(self):
        # 同一オリジン GET では Origin が付かないブラウザもある
        status, body, _ = self.req(
            "GET", "/okaeri/v1/music/status",
            headers={
                "Sec-Fetch-Site": "same-origin",
                "Tailscale-User-Login": "user@example.com",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["album_id"], "bill-evans")

    def test_cross_origin_still_rejected(self):
        status, _, _ = self.req(
            "GET", "/okaeri/v1/music/status",
            headers={
                "Origin": "https://evil.example",
                "Tailscale-User-Login": "user@example.com",
            },
        )
        self.assertEqual(status, 401)

    def test_pairing_endpoint_issues_token(self):
        code = self.player.create_pairing_code()
        status, body, _ = self.req(
            "POST", "/okaeri/v1/music/pair", {"code": code},
            headers={"Origin": "https://muse.ai", "X-Okaeri-Music": "1"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(self.player.verify_token(body["token"]))


if __name__ == "__main__":
    unittest.main()
