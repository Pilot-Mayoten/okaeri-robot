import logging
import tempfile
import textwrap
import unittest
from pathlib import Path

from okaeri import config
from okaeri.app import App
from okaeri.audio import Speaker, card_exists
from okaeri.detector import Obs
from okaeri.probe import Prober
from okaeri.proc import Result


def write_cfg(text, name="config.ini"):
    d = Path(tempfile.mkdtemp())
    p = d / name
    p.write_text(textwrap.dedent(text), encoding="utf-8")
    return str(p)


MIN = "[phone]\nip = 192.168.1.50\n"


class ConfigTests(unittest.TestCase):
    def test_minimal_uses_spec_defaults(self):
        c = config.load(write_cfg(MIN))
        self.assertEqual((c.poll_interval_sec, c.away_threshold_sec, c.arrive_confirm_count), (20, 600, 2))
        self.assertEqual(c.greeting_text, "おかえりなさい！")
        self.assertEqual(c.alsa_device, "plughw:CARD=Headphones,DEV=0")

    def test_missing_ip_is_error(self):
        with self.assertRaises(config.ConfigError):
            config.load(write_cfg("[phone]\nip =\n"))
        with self.assertRaises(config.ConfigError):
            config.load(write_cfg("[detection]\npoll_interval_sec = 20\n"))

    def test_unknown_key_is_error(self):
        with self.assertRaises(config.ConfigError):
            config.load(write_cfg(MIN + "[detection]\naway_treshold_sec = 1\n"))

    def test_bad_values(self):
        for bad in ("[phone]\nip = 999.1.1.1\n",
                    MIN + "[detection]\npoll_interval_sec = abc\n",
                    MIN + "[detection]\naway_threshold_sec = 5\npoll_interval_sec = 20\n",
                    MIN + "[audio]\nvolume_percent = 101\n",
                    MIN + "[audio]\ngreeting_text =\n",
                    MIN + "[logging]\nlevel = LOUD\n"):
            with self.assertRaises(config.ConfigError, msg=bad):
                config.load(write_cfg(bad))

    def test_percent_and_semicolon_in_greeting_are_literal(self):
        c = config.load(write_cfg(MIN + "[audio]\ngreeting_text = おかえり; 100% ！\n"))
        self.assertEqual(c.greeting_text, "おかえり; 100% ！")

    def test_relative_audio_file_resolves_next_to_config(self):
        p = write_cfg(MIN)
        self.assertEqual(config.load(p).audio_file, Path(p).resolve().parent / "okaeri.mp3")

    def test_missing_file(self):
        with self.assertRaises(config.ConfigError):
            config.load("/nonexistent/config.ini")

    def test_example_config_parses_once_ip_is_filled(self):
        ex = (Path(__file__).resolve().parent.parent / "config.example.ini").read_text(encoding="utf-8")
        p = write_cfg(ex.replace("ip =\n", "ip = 192.168.1.50\n", 1))
        config.load(p)
        with self.assertRaises(config.ConfigError):  # IP 未設定のままは起動させない
            config.load(write_cfg(ex))


def cfg(**over):
    p = write_cfg(MIN + "[detection]\ngateway_ip = 192.168.1.1\n")
    c = config.load(p)
    import dataclasses
    return dataclasses.replace(c, **over) if over else c


class FakeRunner:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, argv, timeout, stdin=None):
        self.calls.append(argv)
        return self.handler(argv, stdin)


class ProbeTests(unittest.TestCase):
    def prober(self, phone_up, gw_up, route="default via 192.168.1.1 dev wlan0 proto dhcp\n", **over):
        def h(argv, stdin):
            if argv[0] == "ping":
                ip = argv[-1]
                up = phone_up if ip == "192.168.1.50" else gw_up
                return Result(0 if up else 1)
            if argv[0] == "ip":
                return Result(0, route) if route is not None else Result(1)
            raise AssertionError(argv)
        return Prober(cfg(**over), FakeRunner(h))

    def test_present(self):
        self.assertIs(self.prober(True, False).observe(), Obs.PRESENT)

    def test_absent_when_gateway_alive(self):
        self.assertIs(self.prober(False, True).observe(), Obs.ABSENT)

    def test_unknown_when_gateway_down(self):
        self.assertIs(self.prober(False, False).observe(), Obs.UNKNOWN)

    def test_unknown_when_no_default_route(self):
        p = self.prober(False, True, route="", gateway_ip="")
        self.assertIs(p.observe(), Obs.UNKNOWN)
        p = self.prober(False, True, route=None, gateway_ip="")
        self.assertIs(p.observe(), Obs.UNKNOWN)

    def test_gateway_autodetect(self):
        p = self.prober(False, True, gateway_ip="")
        self.assertIs(p.observe(), Obs.ABSENT)
        self.assertEqual(p.gateway(), "192.168.1.1")

    def test_ping_argv(self):
        p = self.prober(True, True)
        p.observe()
        self.assertEqual(p.runner.calls[0], ["ping", "-n", "-q", "-c", "3", "-W", "2", "192.168.1.50"])


class AudioTests(unittest.TestCase):
    def speaker(self, with_file, fail=()):
        d = Path(tempfile.mkdtemp())
        f = d / "okaeri.mp3"
        if with_file:
            f.write_bytes(b"x")

        def h(argv, stdin):
            if argv[0] in fail:
                return Result(1, err="boom")
            if argv[0] == "open_jtalk":
                Path(argv[argv.index("-ow") + 1]).write_bytes(b"RIFF")
            return Result(0)
        r = FakeRunner(h)
        return Speaker(cfg(audio_file=f, volume_percent=42), r), r

    def test_mp3_plays_on_headphone_device_after_volume(self):
        s, r = self.speaker(True)
        self.assertTrue(s.speak())
        self.assertEqual(r.calls[0], ["amixer", "-M", "-q", "-c", "Headphones", "sset", "Headphones", "42%"])
        self.assertEqual(r.calls[1][:4], ["mpg123", "-q", "-a", "plughw:CARD=Headphones,DEV=0"])
        self.assertEqual(len(r.calls), 2)

    def test_volume_failure_means_no_playback(self):
        s, r = self.speaker(True, fail=("amixer",))
        self.assertFalse(s.speak())
        self.assertEqual([c[0] for c in r.calls], ["amixer"])

    def test_playback_failure_is_not_retried_or_replaced(self):
        s, r = self.speaker(True, fail=("mpg123",))
        self.assertFalse(s.speak())
        self.assertEqual([c[0] for c in r.calls], ["amixer", "mpg123"])  # TTS には落ちない

    def test_missing_file_falls_back_to_tts(self):
        s, r = self.speaker(False)
        self.assertTrue(s.speak())
        self.assertEqual([c[0] for c in r.calls], ["amixer", "open_jtalk", "aplay"])
        self.assertIn("plughw:CARD=Headphones,DEV=0", r.calls[2])

    def test_missing_command_does_not_raise(self):
        def h(argv, stdin):
            raise FileNotFoundError(argv[0])
        self.assertFalse(Speaker(cfg(), FakeRunner(h)).speak())

    def test_never_uses_default_device(self):
        s, r = self.speaker(True)
        s.speak()
        self.assertTrue(all("-a" in c or c[0] == "amixer" for c in r.calls))

    def test_card_exists(self):
        cards = " 0 [Headphones     ]: bcm2835_headpho - bcm2835 Headphones\n"
        self.assertTrue(card_exists("plughw:CARD=Headphones,DEV=0", cards))
        self.assertFalse(card_exists("plughw:CARD=vc4hdmi,DEV=0", cards))
        self.assertIsNone(card_exists("default", cards))


class AppTests(unittest.TestCase):
    def make_app(self, seq, speak=None, **over):
        spoken = []
        it = iter(seq)
        clock = {"t": 0.0}

        def observe():
            o = next(it)
            if isinstance(o, Exception):
                raise o
            return o

        def default_speak():
            spoken.append(1)
            return True
        app = App(cfg(startup_grace_sec=0, **over), observe, speak or default_speak, lambda: clock["t"])
        return app, spoken, clock

    def run_seq(self, app, n, clock):
        for _ in range(n):
            app.step()
            clock["t"] += 20

    def test_speaks_exactly_once_per_arrival(self):
        P, A = Obs.PRESENT, Obs.ABSENT
        app, spoken, clock = self.make_app([P] * 3 + [A] * 35 + [P] * 100)
        self.run_seq(app, 138, clock)
        self.assertEqual(len(spoken), 1)

    def test_observe_exception_is_unknown_and_silent(self):
        P = Obs.PRESENT
        app, spoken, clock = self.make_app([P, OSError("x")] + [P] * 5)
        with self.assertLogs("okaeri", level="WARNING"):
            self.run_seq(app, 7, clock)
        self.assertEqual(spoken, [])

    def test_speak_exception_does_not_stop_loop_or_repeat(self):
        P, A = Obs.PRESENT, Obs.ABSENT

        def bad():
            raise RuntimeError("audio exploded")
        app, _, clock = self.make_app([P] + [A] * 35 + [P] * 50, speak=bad)
        with self.assertLogs("okaeri", level="ERROR"):
            self.run_seq(app, 86, clock)
        self.assertEqual(app.detector.state.value, "HOME")

    def test_heartbeat_logged(self):
        app, _, clock = self.make_app([Obs.PRESENT] * 200, heartbeat_interval_sec=100)
        with self.assertLogs("okaeri", level="INFO") as cm:
            self.run_seq(app, 20, clock)
        self.assertTrue(any("稼働中" in m for m in cm.output))


if __name__ == "__main__":
    unittest.main()
