"""音楽の自動再生 (v1.4) のテスト。実機の音は出さず、偽プロセスで確かめる。"""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from okaeri.config import Config, ConfigError, load_config
from okaeri.music import MusicPlayer, load_playlist, send_command


class FakeProc:
    def __init__(self, cmd):
        self.cmd = cmd
        self._rc = None

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        if self._rc is None:
            # watcher スレッドが待つ分は、テストが finish() するまで止める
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

    def finish(self):
        self._rc = 0


class MusicTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.tracks = []
        for name in ("01_a.mp3", "02_b.mp3"):
            track = base / name
            track.write_bytes(b"fake")
            self.tracks.append(track)
        self.playlist = base / "playlist.m3u"
        self.playlist.write_text(
            "#EXTM3U\n#EXTINF:100,A\n01_a.mp3\n#EXTINF:100,B\n02_b.mp3\n", encoding="utf-8"
        )
        self.procs: list[FakeProc] = []
        self.volumes: list[str] = []
        self.now = [1000.0]
        self.cfg = Config(
            phone_ip="192.168.1.50",
            music_enabled=True,
            music_playlist=str(self.playlist),
            music_volume_percent=80,
            music_fade_sec=0,
            music_state_file=str(base / "music.state.json"),
            music_control_file=str(base / "music.control.json"),
            music_status_file=str(base / "music.status.json"),
        )

    def tearDown(self):
        self.tmp.cleanup()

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


class PlaylistTest(MusicTestBase):
    def test_load_playlist_ignores_comments_and_resolves_relative(self):
        tracks = load_playlist(self.playlist)
        self.assertEqual([t.name for t in tracks], ["01_a.mp3", "02_b.mp3"])
        self.assertTrue(all(t.is_absolute() for t in tracks))


class PlaybackTest(MusicTestBase):
    def test_start_auto_plays_first_track_at_music_volume(self):
        player = self.make_player()
        self.assertTrue(player.start_auto())
        self.assertEqual(len(self.procs), 1)
        self.assertIn("01_a.mp3", self.procs[0].cmd[-1])
        self.assertIn("80%", self.volumes)
        self.assertTrue(player.status()["playing"])
        player.shutdown()

    def test_pause_saves_position_and_resume_skips_frames(self):
        player = self.make_player()
        player.start_auto()
        self.now[0] += 30
        player.pause()
        self.assertFalse(player.status()["playing"])
        self.assertAlmostEqual(player.status()["position_sec"], 30.0)
        player.play()
        self.assertIn("-k", self.procs[-1].cmd)
        player.shutdown()

    def test_natural_end_advances_and_loops(self):
        player = self.make_player()
        player.start_auto()
        self.procs[0].finish()
        deadline = time.time() + 2
        while len(self.procs) < 2 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(self.procs), 2)
        self.assertIn("02_b.mp3", self.procs[1].cmd[-1])
        player.shutdown()

    def test_manual_stop_latches_until_next_arrival(self):
        player = self.make_player()
        player.start_auto()
        player.stop()
        state = json.loads(Path(self.cfg.music_state_file).read_text())
        self.assertTrue(state["manual_stop"])
        # 次の帰宅でラッチが解けて再生する
        self.assertTrue(player.start_auto())
        self.assertTrue(player.status()["playing"])
        player.shutdown()

    def test_stop_auto_keeps_position(self):
        player = self.make_player()
        player.start_auto()
        self.now[0] += 12
        player.stop_auto()
        self.assertFalse(player.status()["playing"])
        self.assertAlmostEqual(player.status()["position_sec"], 12.0)

    def test_next_track(self):
        player = self.make_player()
        player.start_auto()
        self.assertTrue(player.next())
        self.assertIn("02_b.mp3", self.procs[-1].cmd[-1])
        self.assertEqual(player.status()["position_sec"], 0.0)
        player.shutdown()

    def test_state_survives_restart(self):
        player = self.make_player()
        player.start_auto()
        self.now[0] += 45
        player.pause()
        player2 = self.make_player()
        self.assertAlmostEqual(player2.status()["position_sec"], 45.0)


class SpeechPriorityTest(MusicTestBase):
    def test_suspended_pauses_and_resumes(self):
        player = self.make_player()
        player.start_auto()
        with player.suspended_for_speech():
            self.assertFalse(player.status()["playing"])
        self.assertTrue(player.status()["playing"])
        self.assertEqual(len(self.procs), 2)
        player.shutdown()

    def test_suspended_does_not_resume_when_away(self):
        player = self.make_player()
        player.start_auto()
        with player.suspended_for_speech():
            player.set_home(False)
        self.assertFalse(player.status()["playing"])

    def test_suspended_noop_when_not_playing(self):
        player = self.make_player()
        with player.suspended_for_speech():
            pass
        self.assertEqual(len(self.procs), 0)


class ControlFileTest(MusicTestBase):
    def test_poll_control_executes_cli_command(self):
        player = self.make_player()
        player.poll_control()  # 起動時点の基準を作る (ファイルなし)
        Path(self.cfg.music_control_file).write_text(
            json.dumps({"command": "play", "at": time.time()}), encoding="utf-8"
        )
        # mtime の解像度で取りこぼさないよう、基準を過去にする
        player._control_mtime = 0
        player.poll_control()
        self.assertTrue(player.status()["playing"])
        status = send_command(self.cfg, "status")
        self.assertTrue(status["playing"])
        player.shutdown()

    def test_command_after_startup_without_control_file(self):
        player = self.make_player()
        player.poll_control()  # 起動時、制御ファイルはまだ無い
        Path(self.cfg.music_control_file).write_text(
            json.dumps({"command": "play", "at": time.time()}), encoding="utf-8"
        )
        player.poll_control()
        self.assertTrue(player.status()["playing"])
        player.shutdown()

    def test_old_command_not_executed_on_startup(self):
        Path(self.cfg.music_control_file).write_text(
            json.dumps({"command": "play", "at": time.time()}), encoding="utf-8"
        )
        player = self.make_player()
        player.poll_control()
        self.assertFalse(player.status()["playing"])


class ConfigTest(MusicTestBase):
    def test_music_enabled_requires_playlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text('phone_ip = "192.168.1.50"\nmusic_enabled = true\n')
            with self.assertRaises(ConfigError):
                load_config(path)

    def test_music_defaults_filled_from_config_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(
                'phone_ip = "192.168.1.50"\nmusic_enabled = true\n'
                'music_playlist = "~/music/playlist.m3u"\n'
            )
            cfg = load_config(path)
            self.assertTrue(cfg.music_state_file.endswith("music.state.json"))
            self.assertTrue(cfg.music_control_file.endswith("music.control.json"))


if __name__ == "__main__":
    unittest.main()
