import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from okaeri.config import Config, ConfigError, load_config
from okaeri.speaker import Speaker


def write(tmp, text):
    p = Path(tmp) / "config.toml"
    p.write_text(text, encoding="utf-8")
    return p


class ConfigTest(unittest.TestCase):
    def test_example_config_loads(self):
        root = Path(__file__).resolve().parent.parent
        cfg = load_config(root / "config.example.toml")
        self.assertEqual(cfg.away_threshold_sec, 1800)
        self.assertEqual(cfg.poll_interval_sec, 5)
        self.assertEqual(cfg.arrive_confirm_count, 2)
        self.assertEqual(cfg.greeting_text, "おかえりなさい！")

    def test_minimal_config_and_relative_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(write(tmp, 'phone_ip = "192.168.151.1"\n'))
            self.assertEqual(cfg.audio_file, str(Path(tmp).resolve() / "okaeri.mp3"))
            self.assertEqual(cfg.log_file, str(Path(tmp).resolve() / "okaeri.log"))

    def test_missing_file(self):
        with self.assertRaises(ConfigError):
            load_config("/nonexistent/config.toml")

    def test_missing_phone_ip(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigError):
                load_config(write(tmp, "poll_interval_sec = 20\n"))

    def test_typo_key_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ConfigError, "phone_ipp"):
                load_config(write(tmp, 'phone_ip = "192.168.1.5"\nphone_ipp = 1\n'))

    def test_bad_values(self):
        bad = [
            'phone_ip = "not-an-ip"',
            'phone_ip = "fe80::1"',
            'phone_ip = "192.168.1.5"\nvolume_percent = 150',
            'phone_ip = "192.168.1.5"\npoll_interval_sec = 0',
            'phone_ip = "192.168.1.5"\narrive_confirm_count = 0',
            'phone_ip = "192.168.1.5"\nnetwork_check_host = "router"',
            'phone_ip = "192.168.1.5"\ngreeting_text = " "',
            'phone_ip = "192.168.1.5"\npoll_interval_sec = "fast"',
            'phone_ip = "192.168.1.5"\narrive_confirm_count = 2.5',
            'phone_ip = "192.168.1.5"\nvolume_percent = true',
            'phone_ip = 12345',
            'phone_ip = ',
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for text in bad:
                with self.subTest(text=text), self.assertRaises(ConfigError):
                    load_config(write(tmp, text + "\n"))


class BriefConfigTest(unittest.TestCase):
    TOKEN = "x" * 40

    def load(self, extra):
        with tempfile.TemporaryDirectory() as tmp:
            return load_config(write(tmp, 'phone_ip = "192.168.1.5"\n' + extra + "\n")), tmp

    def test_defaults_keep_v1_behaviour(self):
        cfg, _ = self.load("")
        self.assertFalse(cfg.brief_enabled)
        self.assertEqual(cfg.brief_token, "")
        self.assertEqual((cfg.brief_volume_start_percent, cfg.brief_volume_percent), (30, 70))

    def test_example_has_brief_disabled_and_empty_token(self):
        root = Path(__file__).resolve().parent.parent
        cfg = load_config(root / "config.example.toml")
        self.assertFalse(cfg.brief_enabled)
        self.assertEqual(cfg.brief_token, "")  # 本物のトークンをサンプルに書かない

    def test_paths_are_relative_to_config_folder(self):
        cfg, tmp = self.load("")
        self.assertEqual(cfg.brief_dir, str(Path(tmp).resolve() / "brief"))
        # 既存の config.toml に項目が無くても、ロックファイルは有効になる
        self.assertEqual(cfg.speech_lock_file, str(Path(tmp).resolve() / "okaeri.speech.lock"))

    def test_enabled_requires_a_good_token(self):
        bad = [
            "brief_enabled = true",
            'brief_enabled = true\nbrief_token = "short"',
            'brief_enabled = true\nbrief_token = "' + "x" * 20 + " " + "y" * 20 + '"',
            'brief_enabled = true\nbrief_token = "' + "あ" * 40 + '"',
        ]
        for text in bad:
            with self.subTest(text=text[:40]), self.assertRaises(ConfigError):
                self.load(text)
        cfg, _ = self.load(f'brief_enabled = true\nbrief_token = "{self.TOKEN}"')
        self.assertTrue(cfg.brief_enabled)

    def test_token_is_not_shown_in_errors_or_repr(self):
        secret = "S3cretS3cretS3cretS3cretS3cretS3cret99"
        cfg, _ = self.load(f'brief_enabled = true\nbrief_token = "{secret}"')
        self.assertNotIn(secret, repr(cfg))
        with self.assertRaises(ConfigError) as cm:
            self.load(f"brief_enabled = true\nbrief_token = 123456789012345678901234567890123")
        self.assertNotIn("123456789012345678901234567890123", str(cm.exception))
        with self.assertRaises(ConfigError) as cm:
            self.load(f'brief_enabled = true\nbrief_token = "{secret} with space"')
        self.assertNotIn(secret, str(cm.exception))

    def test_bad_brief_values(self):
        bad = [
            "brief_port = 80",
            "brief_port = 70000",
            "brief_volume_percent = 120",
            "brief_volume_start_percent = 80\nbrief_volume_percent = 60",  # 小さく始めて上げる
            "brief_volume_ramp_sec = -1",
            "brief_max_bytes = 0",
            "brief_max_play_sec = 0",
            'brief_enabled = "yes"',
            "speech_gap_sec = -1",
            'brief_dir = ""',
        ]
        for text in bad:
            with self.subTest(text=text), self.assertRaises(ConfigError):
                self.load(text)

    def test_greeting_volume_is_separate_from_brief_volume(self):
        cfg, _ = self.load("volume_percent = 90\nbrief_volume_percent = 50\nbrief_volume_start_percent = 20")
        self.assertEqual((cfg.volume_percent, cfg.brief_volume_percent), (90, 50))


class FakeRun:
    """subprocess.run の代わり。呼ばれたコマンドを記録し、fail に含まれる名前は失敗させる。"""

    def __init__(self, fail=(), missing=()):
        self.calls = []
        self.fail = set(fail)
        self.missing = set(missing)

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd[0] in self.missing:
            raise FileNotFoundError(cmd[0])
        if cmd[0] in self.fail:
            raise subprocess.CalledProcessError(1, cmd, stderr=b"boom")
        return subprocess.CompletedProcess(cmd, 0)


class SpeakerTest(unittest.TestCase):
    def cfg(self, tmp, with_mp3=True, **kw):
        mp3 = Path(tmp) / "okaeri.mp3"
        if with_mp3:
            mp3.write_bytes(b"x")
        jt = Path(tmp) / "jtalk"
        jt.write_text("x")
        return Config(
            phone_ip="192.168.1.5", audio_file=str(mp3),
            open_jtalk_dict=str(jt), open_jtalk_voice=str(jt), volume_percent=70, **kw,
        )

    def test_plays_mp3_on_headphones_after_setting_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = FakeRun()
            self.assertTrue(Speaker(self.cfg(tmp), run).say())
        names = [c[0] for c in run.calls]
        self.assertEqual(names, ["amixer", "mpg123"])
        self.assertIn("70%", run.calls[0])
        self.assertIn("plughw:CARD=Headphones,DEV=0", run.calls[1])

    def test_plays_wav_with_aplay_on_headphones(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "okaeri.wav"
            wav.write_bytes(b"x")
            cfg = Config(phone_ip="192.168.1.5", audio_file=str(wav), volume_percent=70)
            run = FakeRun()
            self.assertTrue(Speaker(cfg, run).say())
        self.assertEqual([c[0] for c in run.calls], ["amixer", "aplay"])
        self.assertEqual(run.calls[1][-3:-1], ["-D", "plughw:CARD=Headphones,DEV=0"])

    def test_wav_is_found_even_when_config_says_mp3(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "okaeri.wav").write_bytes(b"x")
            cfg = Config(phone_ip="192.168.1.5", audio_file=str(Path(tmp) / "okaeri.mp3"))
            run = FakeRun()
            self.assertTrue(Speaker(cfg, run).say())
        self.assertEqual([c[0] for c in run.calls], ["amixer", "aplay"])
        self.assertTrue(run.calls[1][-1].endswith("okaeri.wav"))

    def test_configured_file_wins_when_both_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "okaeri.wav").write_bytes(b"x")
            (Path(tmp) / "okaeri.mp3").write_bytes(b"x")
            cfg = Config(phone_ip="192.168.1.5", audio_file=str(Path(tmp) / "okaeri.mp3"))
            run = FakeRun()
            Speaker(cfg, run).say()
        self.assertEqual([c[0] for c in run.calls], ["amixer", "mpg123"])

    def test_falls_back_to_tts_when_no_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = FakeRun()
            self.assertTrue(Speaker(self.cfg(tmp, with_mp3=False), run).say())
        self.assertEqual([c[0] for c in run.calls], ["amixer", "open_jtalk", "aplay"])

    def test_falls_back_to_tts_when_player_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = FakeRun(fail={"mpg123"})
            self.assertTrue(Speaker(self.cfg(tmp), run).say())
        self.assertIn("open_jtalk", [c[0] for c in run.calls])

    def test_volume_failure_does_not_block_playback(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = FakeRun(missing={"amixer"})
            self.assertTrue(Speaker(self.cfg(tmp), run).say())

    def test_returns_false_when_nothing_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = FakeRun(missing={"mpg123", "open_jtalk"})
            self.assertFalse(Speaker(self.cfg(tmp), run).say())

    def test_tts_temp_file_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            before = set(os.listdir(tempfile.gettempdir()))
            Speaker(self.cfg(tmp, with_mp3=False), FakeRun()).say()
            after = set(os.listdir(tempfile.gettempdir()))
        self.assertEqual({f for f in after - before if f.startswith("okaeri-")}, set())


if __name__ == "__main__":
    unittest.main()
