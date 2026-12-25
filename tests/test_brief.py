import http.client
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from okaeri.brief import (
    BriefMeta, BriefPlayer, BriefService, BriefStore, RequestError,
    clock_synchronized, looks_like_mp3, parse_meta, ramp_steps,
)
from okaeri.config import Config
from okaeri.receiver import BriefServer, make_handler
from okaeri.speaker import Speaker, SpeechGate

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=JST)
MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 200
TOKEN = "t" * 40


def cfg(tmp, **kw):
    base = dict(
        phone_ip="192.168.1.5", brief_enabled=True, brief_token=TOKEN, brief_dir=str(Path(tmp) / "brief"),
        volume_percent=80, brief_volume_percent=70, brief_volume_start_percent=30, brief_volume_ramp_sec=8.0,
        speech_gap_sec=0.0,
    )
    base.update(kw)
    return Config(**base)


class FakeClock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


class FakePlayer:
    """BriefPlayer の代わり。呼ばれた順と、直前の確認の結果を記録する。"""

    def __init__(self, result=("played", "ok")):
        self.result = result
        self.calls = []

    def play(self, path, precheck, on_start):
        skip = precheck()
        self.calls.append((Path(path).exists(), skip))
        if skip:
            return skip
        on_start()
        return self.result


class Env:
    """BriefService を、時計・在不在・スレッドを差し替えて動かす。スレッドは、その場で実行する。"""

    def __init__(self, tmp, state="HOME", player=None, clock_ok=True, deferred=False, **kw):
        self.cfg = cfg(tmp, **kw)
        self.clock = FakeClock()
        self.state = state
        self.player = player or FakePlayer()
        self.pending = []
        self.deferred = deferred
        self.store = BriefStore(self.cfg.brief_dir, self.clock)
        self.clock_ok = clock_ok
        self.service = BriefService(
            self.cfg, self.store, self.player, lambda: self.state, now=self.clock,
            clock_ok=lambda: self.clock_ok, start_thread=self._start,
        )
        self.service.start()

    def _start(self, fn):
        if self.deferred:
            self.pending.append(fn)
        else:
            fn()

    def run_pending(self):
        while self.pending:
            self.pending.pop(0)()

    def meta(self, date="2026-12-20", expires_in=3600):
        return BriefMeta(date, self.clock() + timedelta(seconds=expires_in))

    def send(self, **kw):
        status, body = self.service.submit(self.meta(**kw), MP3)
        return status, body


class MetaTest(unittest.TestCase):
    def parse(self, **h):
        return parse_meta(lambda k: h.get(k.replace("-", "_")))

    def test_valid(self):
        m = self.parse(X_Brief_Date="2026-12-20", X_Brief_Expires_At="2026-12-20T12:00:00+09:00")
        self.assertEqual(m.date, "2026-12-20")
        self.assertEqual(m.expires_at, datetime(2026, 12, 20, 12, 0, tzinfo=JST))

    def test_z_suffix_is_utc(self):
        m = self.parse(X_Brief_Date="2026-12-20", X_Brief_Expires_At="2026-12-20T03:00:00Z")
        self.assertEqual(m.expires_at, datetime(2026, 12, 20, 12, 0, tzinfo=JST))

    def test_bad_requests(self):
        bad = [
            dict(X_Brief_Expires_At="2026-12-20T12:00:00+09:00"),                          # 日付なし
            dict(X_Brief_Date="20261220", X_Brief_Expires_At="2026-12-20T12:00:00+09:00"),  # 形式違い
            dict(X_Brief_Date="2026-13-40", X_Brief_Expires_At="2026-12-20T12:00:00+09:00"),
            dict(X_Brief_Date="2026-12-20"),                                                # 期限なし
            dict(X_Brief_Date="2026-12-20", X_Brief_Expires_At="tomorrow"),
            dict(X_Brief_Date="2026-12-20", X_Brief_Expires_At="2026-12-20T12:00:00"),      # タイムゾーンなし
        ]
        for h in bad:
            with self.subTest(h=h), self.assertRaises(RequestError) as cm:
                self.parse(**h)
            self.assertEqual(cm.exception.http_status, 400)

    def test_mp3_magic(self):
        self.assertTrue(looks_like_mp3(b"ID3\x04\x00"))
        self.assertTrue(looks_like_mp3(b"\xff\xfb\x90\x00"))
        self.assertFalse(looks_like_mp3(b"RIFF....WAVE"))
        self.assertFalse(looks_like_mp3(b"<html>"))
        self.assertFalse(looks_like_mp3(b""))


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def test_home_plays_once_and_removes_audio(self):
        env = Env(self.tmp)
        status, body = env.send()
        self.assertEqual((status, body["status"]), (202, "accepted"))
        self.assertEqual(env.player.calls, [(True, None)])  # 鳴らす時には、音声ファイルがある
        self.assertEqual(env.store.get("2026-12-20")["status"], "played")
        self.assertFalse(env.store.spool_path.exists())  # 予定の要約は Pi に残さない

    def test_away_is_skipped_and_reported(self):
        env = Env(self.tmp, state="AWAY")
        status, body = env.send()
        self.assertEqual((status, body["status"]), (200, "skipped_away"))
        self.assertEqual(env.player.calls, [])
        self.assertEqual(env.store.get("2026-12-20")["status"], "skipped_away")
        self.assertFalse(env.store.spool_path.exists())

    def test_unknown_state_just_after_boot_is_not_played(self):
        env = Env(self.tmp, state=None)
        status, body = env.send()
        self.assertEqual((status, body["status"], body["reason"]), (503, "not_ready", "state_unknown"))
        self.assertEqual(env.player.calls, [])

    def test_expired_is_not_played(self):
        env = Env(self.tmp)
        status, body = env.send(expires_in=-1)
        self.assertEqual((status, body["status"]), (410, "expired"))
        self.assertEqual(env.player.calls, [])

    def test_resend_after_played_is_not_played_again(self):
        env = Env(self.tmp)
        env.send()
        status, body = env.send()
        self.assertEqual((status, body["status"], body["previous"]), (200, "duplicate", "played"))
        self.assertEqual(len(env.player.calls), 1)

    def test_resend_is_blocked_even_after_expiry_or_away(self):
        env = Env(self.tmp)
        env.send()
        env.state = "AWAY"
        self.assertEqual(env.send(expires_in=-5)[1]["status"], "duplicate")
        self.assertEqual(len(env.player.calls), 1)

    def test_played_record_survives_restart(self):
        env = Env(self.tmp)
        env.send()
        again = Env(self.tmp)  # 同じフォルダで、サービスを作り直す = 再起動
        status, body = again.send()
        self.assertEqual((status, body["status"]), (200, "duplicate"))
        self.assertEqual(again.player.calls, [])

    def test_different_date_plays(self):
        env = Env(self.tmp)
        env.send(date="2026-12-20")
        status, body = env.send(date="2026-12-21")
        self.assertEqual(status, 202)
        self.assertEqual(len(env.player.calls), 2)

    def test_skipped_away_can_be_resent_after_coming_home(self):
        env = Env(self.tmp, state="AWAY")
        env.send()
        env.state = "HOME"
        status, _ = env.send()
        self.assertEqual(status, 202)
        self.assertEqual(env.store.get("2026-12-20")["status"], "played")

    def test_failure_does_not_block_a_retry(self):
        env = Env(self.tmp, player=FakePlayer(("failed", "mpg123 が失敗")))
        env.send()
        self.assertEqual(env.store.get("2026-12-20")["status"], "failed")
        env.player.result = ("played", "ok")
        self.assertEqual(env.send()[0], 202)
        self.assertEqual(env.store.get("2026-12-20")["status"], "played")

    def test_player_exception_is_recorded_as_failed(self):
        class Boom(FakePlayer):
            def play(self, *a):
                raise RuntimeError("boom")

        env = Env(self.tmp, player=Boom())
        self.assertEqual(env.send()[0], 202)
        self.assertEqual(env.store.get("2026-12-20")["status"], "failed")
        self.assertIsNone(env.service._active)

    def test_state_change_while_waiting_for_the_gate_is_rechecked(self):
        # 受け付けたあと、ほかの発声を待つ間に AWAY になったら、鳴らさない
        env = Env(self.tmp, deferred=True)
        self.assertEqual(env.send()[0], 202)
        env.state = "AWAY"
        env.run_pending()
        self.assertEqual(env.player.calls, [(True, ("skipped_away", "再生の直前の状態=AWAY。音声は捨てました"))])
        self.assertEqual(env.store.get("2026-12-20")["status"], "skipped_away")
        self.assertFalse(env.store.spool_path.exists())

    def test_expiry_while_waiting_for_the_gate_is_rechecked(self):
        env = Env(self.tmp, deferred=True)
        env.send(expires_in=60)
        env.clock.t += timedelta(seconds=120)
        env.run_pending()
        self.assertEqual(env.store.get("2026-12-20")["status"], "expired")

    def test_second_brief_while_one_is_pending_is_busy(self):
        env = Env(self.tmp, deferred=True)
        env.send(date="2026-12-20")
        status, body = env.send(date="2026-12-21")
        self.assertEqual((status, body["reason"]), (503, "busy"))
        env.run_pending()
        self.assertEqual(env.send(date="2026-12-21")[0], 202)

    def test_same_date_while_pending_is_duplicate(self):
        env = Env(self.tmp, deferred=True)
        env.send()
        self.assertEqual(env.send()[1]["status"], "duplicate")
        env.run_pending()
        self.assertEqual(len(env.player.calls), 1)

    def test_unsynced_clock_is_refused(self):
        env = Env(self.tmp, clock_ok=False)
        status, body = env.send()
        self.assertEqual((status, body["reason"]), (503, "clock_not_synced"))
        env.cfg  # 設定で無効にできる
        env2 = Env(self.tmp + "x", clock_ok=False, brief_require_ntp_sync=False)
        self.assertEqual(env2.send()[0], 202)

    def test_restart_while_playing_is_not_replayed(self):
        # 再生中に止まった (電源断など) 日付は、再送されても鳴らさない
        env = Env(self.tmp, deferred=True)
        env.send()
        env.store.set("2026-12-20", "playing")
        again = Env(self.tmp)
        self.assertEqual(again.store.get("2026-12-20")["status"], "interrupted")
        self.assertEqual(again.send()[1]["status"], "duplicate")
        self.assertEqual(again.player.calls, [])

    def test_restart_before_playing_allows_retry_and_cleans_audio(self):
        env = Env(self.tmp, deferred=True)
        env.send()  # accepted のまま、スレッドが動く前に止まった
        self.assertTrue(env.store.spool_path.exists())
        again = Env(self.tmp)
        self.assertFalse(again.store.spool_path.exists())
        self.assertEqual(again.send()[0], 202)

    def test_corrupt_state_file_is_set_aside(self):
        d = Path(self.tmp) / "brief"
        d.mkdir()
        (d / "state.json").write_text("{not json", encoding="utf-8")
        with self.assertLogs("okaeri", level="ERROR"):
            env = Env(self.tmp)
        self.assertTrue((d / "state.json.bad").exists())
        self.assertEqual(env.send()[0], 202)

    def test_old_records_are_pruned(self):
        env = Env(self.tmp)
        env.send(date="2026-10-01")
        env.clock.t += timedelta(days=61)
        env.send(date="2026-12-21")
        self.assertIsNone(env.store.get("2026-10-01"))

    def test_status_lookup(self):
        env = Env(self.tmp)
        env.send()
        status, body = env.service.status("2026-12-20")
        self.assertEqual((status, body["status"]), (200, "played"))
        self.assertEqual(env.service.status("2026-01-01")[0], 404)

    def test_results_are_logged_with_a_parsable_line(self):
        env = Env(self.tmp, state="AWAY")
        with self.assertLogs("okaeri", level="INFO") as cm:
            env.send()
        self.assertTrue(any("朝ブリーフ結果: AWAY のためスキップ [skipped_away] 日付=2026-12-20" in m
                            for m in cm.output), cm.output)

    def test_audio_content_and_token_never_logged(self):
        env = Env(self.tmp)
        with self.assertLogs("okaeri", level="DEBUG") as cm:
            env.send()
        self.assertNotIn(TOKEN, "\n".join(cm.output))


class FakeProc:
    """Popen の代わり。duration 秒 (偽の時計) たつと終わる。"""

    def __init__(self, clock, duration, rc=0):
        self.clock, self.end, self.rc = clock, clock.now + duration, rc
        self.killed = False
        self.returncode = None

    def wait(self, timeout=None):
        if self.killed:
            return -9
        if self.clock.now + (timeout if timeout is not None else 1e9) < self.end:
            self.clock.now += timeout
            raise subprocess.TimeoutExpired("mpg123", timeout)
        self.clock.now = max(self.clock.now, self.end)
        self.returncode = self.rc
        return self.rc

    def poll(self):
        return None if (not self.killed and self.clock.now < self.end) else (self.rc if not self.killed else -9)

    def kill(self):
        self.killed = True


class PlayClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class PlayerTest(unittest.TestCase):
    def make(self, duration=20, rc=0, **kw):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clock = PlayClock()
        self.events = []
        self.procs = []

        def run(cmd, **_):
            self.events.append(("vol", cmd[-1]))
            return subprocess.CompletedProcess(cmd, 0)

        def popen(cmd, **_):
            self.events.append(("play", cmd))
            p = FakeProc(self.clock, duration, rc)
            self.procs.append(p)
            return p

        c = cfg(self._tmp.name, **kw)
        return BriefPlayer(c, SpeechGate(0), run=run, popen=popen, clock=self.clock), c

    def vols(self):
        return [v for k, v in self.events if k == "vol"]

    def test_ramp_steps_shape(self):
        steps = ramp_steps(30, 70, 8)
        self.assertEqual(steps[0][1] > 30, True)
        self.assertEqual(steps[-1], (8.0, 70))
        self.assertEqual([p for _, p in steps], sorted(p for _, p in steps))
        self.assertEqual(ramp_steps(70, 70, 8), [])
        self.assertEqual(ramp_steps(30, 70, 0), [])

    def test_starts_quiet_ramps_up_then_restores_greeting_volume(self):
        player, _ = self.make(duration=20)
        result = player.play("/x/a.mp3", lambda: None, lambda: self.events.append(("start", None)))
        self.assertEqual(result[0], "played")
        kinds = [k for k, _ in self.events]
        self.assertEqual(kinds[:3], ["start", "vol", "play"])  # 音量を下げてから鳴らし始める
        self.assertEqual(self.events[1][1], "30%")
        vols = [int(v.rstrip("%")) for v in self.vols()]
        self.assertEqual(vols[:-1], sorted(vols[:-1]))  # 上がる一方
        self.assertEqual(vols[-2], 70)                  # 最後は朝ブリーフの音量
        self.assertEqual(vols[-1], 80)                  # 終わったら、挨拶の音量に戻す
        cmd = [c for k, c in self.events if k == "play"][0]
        self.assertEqual(cmd[0], "mpg123")
        self.assertIn("plughw:CARD=Headphones,DEV=0", cmd)

    def test_greeting_and_brief_volumes_are_independent(self):
        player, _ = self.make(brief_volume_percent=55, brief_volume_start_percent=55, volume_percent=90)
        player.play("/x/a.mp3", lambda: None, lambda: None)
        self.assertEqual(self.vols(), ["55%", "90%"])  # ランプ無し: 朝ブリーフの音量で始めて、挨拶の音量に戻す

    def test_short_audio_finishing_during_ramp_is_ok(self):
        player, _ = self.make(duration=2)
        self.assertEqual(player.play("/x/a.mp3", lambda: None, lambda: None)[0], "played")

    def test_precheck_skip_means_no_sound_and_no_volume_change(self):
        player, _ = self.make()
        result = player.play("/x/a.mp3", lambda: ("skipped_away", "AWAY"), lambda: self.fail("started"))
        self.assertEqual(result, ("skipped_away", "AWAY"))
        self.assertEqual(self.events, [])

    def test_too_long_is_killed(self):
        player, _ = self.make(duration=10_000, brief_max_play_sec=30)
        code, detail = player.play("/x/a.mp3", lambda: None, lambda: None)
        self.assertEqual(code, "failed")
        self.assertTrue(self.procs[0].killed)

    def test_player_failure(self):
        player, _ = self.make(rc=1)
        self.assertEqual(player.play("/x/a.mp3", lambda: None, lambda: None)[0], "failed")

    def test_missing_mpg123(self):
        player, _ = self.make()

        def popen(cmd, **_):
            raise FileNotFoundError("mpg123")

        player._popen = popen
        code, detail = player.play("/x/a.mp3", lambda: None, lambda: None)
        self.assertEqual(code, "failed")
        self.assertIn("mpg123", detail)

    def test_amixer_failure_does_not_stop_playback(self):
        player, _ = self.make()

        def run(cmd, **_):
            raise FileNotFoundError("amixer")

        player._run = run
        self.assertEqual(player.play("/x/a.mp3", lambda: None, lambda: None)[0], "played")


class GateTest(unittest.TestCase):
    def test_second_speaker_waits_for_the_first(self):
        gate = SpeechGate(0)
        order = []
        started = threading.Event()

        def first():
            with gate:
                order.append("brief-start")
                started.set()
                time.sleep(0.2)
                order.append("brief-end")

        def second():
            started.wait()
            with gate:
                order.append("greeting")

        ts = [threading.Thread(target=first), threading.Thread(target=second)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(5)
        self.assertEqual(order, ["brief-start", "brief-end", "greeting"])

    def test_gap_after_previous_utterance(self):
        now = [100.0]
        slept = []
        gate = SpeechGate(1.0, clock=lambda: now[0], sleep=slept.append)
        with gate:
            pass
        now[0] += 0.4  # 終わって 0.4 秒後に、次の発声
        with gate:
            pass
        self.assertEqual(len(slept), 1)
        self.assertAlmostEqual(slept[0], 0.6, places=3)

    def test_no_gap_wait_when_long_enough(self):
        now = [100.0]
        slept = []
        gate = SpeechGate(1.0, clock=lambda: now[0], sleep=slept.append)
        with gate:
            pass
        now[0] += 5
        with gate:
            pass
        self.assertEqual(slept, [])

    def test_lock_file_serializes_separate_gates_like_separate_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = str(Path(tmp) / "speech.lock")
            a, b = SpeechGate(0, lock), SpeechGate(0, lock)  # 別々に開く = 別プロセスと同じ扱い
            order = []
            started = threading.Event()

            def first():
                with a:
                    started.set()
                    order.append("a-start")
                    time.sleep(0.2)
                    order.append("a-end")

            def second():
                started.wait()
                with b:
                    order.append("b")

            ts = [threading.Thread(target=first), threading.Thread(target=second)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(5)
            self.assertEqual(order, ["a-start", "a-end", "b"])

    def test_greeting_waits_while_brief_holds_the_gate(self):
        gate = SpeechGate(0)
        calls = []

        def run(cmd, **kw):
            calls.append(cmd[0])
            return subprocess.CompletedProcess(cmd, 0)

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "okaeri.mp3").write_bytes(b"x")
            speaker = Speaker(Config(phone_ip="192.168.1.5", audio_file=str(Path(tmp) / "okaeri.mp3")), run, gate)
            done = threading.Event()
            with gate:  # 朝ブリーフの再生中
                t = threading.Thread(target=lambda: (speaker.say(), done.set()))
                t.start()
                time.sleep(0.15)
                self.assertFalse(done.is_set())  # 挨拶は、待っている
                self.assertEqual(calls, [])      # 音量も触らず、鳴らしてもいない
            t.join(5)
            self.assertTrue(done.is_set())
            self.assertEqual(calls, ["amixer", "mpg123"])


class ClockTest(unittest.TestCase):
    def test_synchronized_values(self):
        def run_out(out):
            return lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=out)

        self.assertTrue(clock_synchronized(run_out("yes\n")))
        self.assertFalse(clock_synchronized(run_out("no\n")))
        self.assertTrue(clock_synchronized(run_out("")))  # 分からないときは止めない

        def missing(cmd, **kw):
            raise FileNotFoundError

        self.assertTrue(clock_synchronized(missing))


class HttpTest(unittest.TestCase):
    """実際に HTTP サーバを立てて、ヘッダ・認証・応答を確かめる。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env = Env(self._tmp.name, brief_max_bytes=5000)
        handler = make_handler(self.env.service, TOKEN, self.env.cfg.brief_max_bytes)
        self.server = BriefServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            raw = r.read()
            return r.status, json.loads(raw), dict(r.getheaders())
        finally:
            c.close()

    def post(self, body=MP3, token=TOKEN, date="2026-12-20", expires="2026-12-20T12:00:00+09:00", **extra):
        h = {"Content-Type": "audio/mpeg"}
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        if date:
            h["X-Brief-Date"] = date
        if expires:
            h["X-Brief-Expires-At"] = expires
        h.update(extra)
        return self.req("POST", "/okaeri/v1/brief", body, h)

    def test_health_needs_no_token_and_says_nothing(self):
        status, body, _ = self.req("GET", "/okaeri/v1/health")
        self.assertEqual((status, body), (200, {"ok": True}))

    def test_post_plays_and_resend_is_duplicate(self):
        status, body, _ = self.post()
        self.assertEqual((status, body["status"]), (202, "accepted"))
        self.assertEqual(len(self.env.player.calls), 1)
        status, body, _ = self.post()
        self.assertEqual((status, body["status"]), (200, "duplicate"))
        self.assertEqual(len(self.env.player.calls), 1)

    def test_auth_failures(self):
        for token in (None, "wrong", TOKEN + "x", ""):
            with self.subTest(token=token):
                status, body, _ = self.post(token=token)
                self.assertEqual((status, body["status"]), (401, "unauthorized"))
        status, _, _ = self.post(Authorization=f"Basic {TOKEN}", token=None)
        self.assertEqual(status, 401)
        self.assertEqual(self.env.player.calls, [])

    def test_get_status_needs_token(self):
        self.post()
        self.assertEqual(self.req("GET", "/okaeri/v1/brief/2026-12-20")[0], 401)
        status, body, _ = self.req("GET", "/okaeri/v1/brief/2026-12-20", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual((status, body["status"]), (200, "played"))
        status, _, _ = self.req("GET", "/okaeri/v1/brief/2026-01-01", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(status, 404)

    def test_missing_headers_and_bad_audio(self):
        self.assertEqual(self.post(date=None)[0], 400)
        self.assertEqual(self.post(expires=None)[0], 400)
        self.assertEqual(self.post(expires="2026-12-20T12:00:00")[0], 400)
        self.assertEqual(self.post(body=b"RIFF" + b"\x00" * 100)[0], 415)
        self.assertEqual(self.env.player.calls, [])

    def test_too_large_and_no_length(self):
        self.assertEqual(self.post(body=MP3 + b"\x00" * 6000)[0], 413)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest("POST", "/okaeri/v1/brief")
        c.putheader("Authorization", f"Bearer {TOKEN}")
        c.endheaders()
        self.assertEqual(c.getresponse().status, 411)
        c.close()

    def test_expired_and_away_status_codes(self):
        status, body, _ = self.post(expires="2020-01-01T00:00:00+09:00", date="2026-12-22")
        self.assertEqual((status, body["status"]), (410, "expired"))
        self.env.state = "AWAY"
        status, body, _ = self.post(date="2026-12-23")
        self.assertEqual((status, body["status"]), (200, "skipped_away"))

    def test_not_ready_has_retry_after(self):
        self.env.state = None
        status, body, headers = self.post()
        self.assertEqual(status, 503)
        self.assertEqual(headers.get("Retry-After"), "60")

    def test_unknown_paths(self):
        # ルートは音楽操作ページへリダイレクトする (v1.7)。本文は空なので req は使わない
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request("GET", "/")
            r = c.getresponse()
            r.read()
            self.assertEqual(r.status, 302)
            self.assertEqual(r.getheader("Location"), "/music")
        finally:
            c.close()
        self.assertEqual(self.req("GET", "/nope")[0], 404)
        self.assertEqual(self.req("POST", "/okaeri/v1/other", b"x", {"Content-Length": "1"})[0], 404)

    def test_token_not_in_logs_even_on_failure(self):
        with self.assertLogs("okaeri", level="DEBUG") as cm:
            self.post(token="guess-guess-guess")
            self.post()
        self.assertNotIn(TOKEN, "\n".join(cm.output))
        self.assertNotIn("guess-guess-guess", "\n".join(cm.output))
        self.assertTrue(any("認証に失敗" in m for m in cm.output))


if __name__ == "__main__":
    unittest.main()
