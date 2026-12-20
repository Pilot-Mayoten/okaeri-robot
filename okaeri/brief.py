"""朝ブリーフ (v1.1): Muse が作った音声ファイル (mp3) を受け取り、条件を満たすときだけ再生する。

時刻の決定は Muse 側が正。Pi は予定を持たず、Muse が送ってきた音声を、次の条件で再生する。
  - 在宅判定が HOME のときだけ (AWAY・状態未確定ならスキップ)
  - 有効期限内のものだけ (期限切れは再生しない)
  - 同じ日付のブリーフは1回だけ (再送・再起動で二重に再生しない)
  - 帰宅の挨拶と重ならない (SpeechGate で直列化)
  - 音量は小さく始めて、徐々に上げる (帰宅の挨拶の音量とは別設定)

結果は、ログに「朝ブリーフ結果: ...」の形で日時付きで残り、`--report` で見られる。
音声の中身 (予定の要約) は、再生後に Pi から消す。ログにも書かない。
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from .config import Config
from .speaker import SpeechGate

log = logging.getLogger("okaeri")

# --- 結果の種類 (ログ・応答・記録で共通) ---
RESULT_LABELS = {
    "played": "再生した",
    "skipped_away": "AWAY のためスキップ",
    "expired": "期限切れのため再生しない",
    "failed": "再生に失敗",
    "duplicate": "同じ日付は再生済みのため再生しない",
    "not_ready": "今は受け付けられない",
    "interrupted": "再生の途中で止まった",
}
# これらの状態の日付は、再送されても再生しない (再生した・再生中・再生の途中で止まった)
BLOCKING = frozenset({"accepted", "playing", "played", "interrupted"})
# 失敗や期限切れは、同じ日付をもう一度送れば、再生を試みる

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
RECORD_KEEP_SEC = 60 * 24 * 3600


class RequestError(Exception):
    """リクエストの誤り。http_status と code は、そのまま応答に使う。"""

    def __init__(self, http_status: int, code: str, message: str):
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class BriefMeta:
    date: str  # YYYY-MM-DD。「どの日のブリーフか」。二重再生の防止はこれで見る
    expires_at: datetime  # タイムゾーン付き。これを過ぎたら再生しない


def parse_meta(get_header: Callable[[str], str | None]) -> BriefMeta:
    raw_date = (get_header("X-Brief-Date") or "").strip()
    ok = bool(DATE_RE.match(raw_date))
    if ok:
        try:
            datetime.strptime(raw_date, "%Y-%m-%d")
        except ValueError:
            ok = False
    if not ok:
        raise RequestError(400, "bad_date", "X-Brief-Date は YYYY-MM-DD (例 2026-12-20) で指定してください")
    raw_exp = (get_header("X-Brief-Expires-At") or "").strip()
    if not raw_exp:
        raise RequestError(400, "bad_expires", "X-Brief-Expires-At (有効期限) が必要です")
    try:
        exp = datetime.fromisoformat(raw_exp)
    except ValueError:
        raise RequestError(
            400, "bad_expires", "X-Brief-Expires-At は ISO 8601 (例 2026-12-20T12:00:00+09:00) で指定してください"
        ) from None
    if exp.tzinfo is None:
        raise RequestError(400, "bad_expires", "X-Brief-Expires-At には、タイムゾーン (+09:00 や Z) をつけてください")
    return BriefMeta(date=raw_date, expires_at=exp)


def looks_like_mp3(data: bytes) -> bool:
    """mp3 らしいか (ID3 タグか、MPEG フレームの同期ビットで始まる)。Content-Type は信用しない。"""
    if len(data) < 4:
        return False
    return data[:3] == b"ID3" or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)


def clock_synchronized(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> bool:
    """Pi の時計が NTP で合っているか。分からないときは True (確認できないことで止めない)。

    Pi 3 には電池つきの時計が無く、電源投入直後は時刻がずれている。
    有効期限の判定が時計に頼るので、合っていないと分かっているときは、受け付けない。
    """
    try:
        out = run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return True
    return out != "no"


# ---------------------------------------------------------------- 再生済みの記録

class BriefStore:
    """日付ごとの結果を JSON に残す (再起動しても、再生済みを忘れない)。呼び出し側がロックする。"""

    def __init__(self, directory: str | Path, now: Callable[[], datetime]):
        self.dir = Path(directory)
        self.state_path = self.dir / "state.json"
        self.spool_path = self.dir / "incoming.mp3"
        self._now = now
        self._records: dict[str, dict] = {}

    def open(self) -> list[tuple[str, str, str]]:
        """フォルダを用意して記録を読む。前回の途中で止まった分を整理し、(日付, 結果, 詳細) を返す。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self._records = self._load()
        recovered = []
        for date, rec in self._records.items():
            if rec.get("status") == "playing":
                # 再生の途中で止まった。聞こえた可能性があるので、再送されても再生しない (安全側)
                self._set_locked(date, "interrupted", rec.get("expires_at", ""), "再生中にサービスが止まった")
                recovered.append((date, "interrupted", "再生中にサービスが止まった (再送されても再生しません)"))
            elif rec.get("status") == "accepted":
                # 受け付けただけで、鳴らす前に止まった。音声は消えているので、再送すれば再生を試みる
                self._set_locked(date, "failed", rec.get("expires_at", ""), "再生前にサービスが止まった")
                recovered.append((date, "failed", "再生前にサービスが止まった (再送すれば再生を試みます)"))
        self.remove_audio()
        self._prune()
        self._save()
        return recovered

    def _load(self) -> dict[str, dict]:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            records = data["records"]
            if not isinstance(records, dict):
                raise ValueError("records が辞書ではありません")
            return records
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError) as e:
            bad = self.state_path.with_suffix(".json.bad")
            log.error("再生済みの記録を読めませんでした。%s に退避して、空から始めます: %s", bad.name, e)
            try:
                os.replace(self.state_path, bad)
            except OSError:
                pass
            return {}

    def _save(self) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix="state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "records": self._records}, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _set_locked(self, date: str, status: str, expires_at: str = "", detail: str = "") -> None:
        self._records[date] = {
            "status": status,
            "updated_at": self._now().isoformat(timespec="seconds"),
            "expires_at": expires_at,
            "detail": detail,
        }

    def _prune(self) -> None:
        limit = self._now() - timedelta(seconds=RECORD_KEEP_SEC)
        for date in list(self._records):
            try:
                if datetime.fromisoformat(self._records[date]["updated_at"]) < limit:
                    del self._records[date]
            except (KeyError, ValueError, TypeError):
                del self._records[date]

    def get(self, date: str) -> dict | None:
        rec = self._records.get(date)
        return dict(rec, date=date) if rec else None

    def set(self, date: str, status: str, expires_at: str = "", detail: str = "") -> None:
        self._set_locked(date, status, expires_at, detail)
        self._prune()
        self._save()

    def write_audio(self, data: bytes) -> Path:
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix="incoming-", suffix=".tmp")  # 0600 で作られる
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, self.spool_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return self.spool_path

    def remove_audio(self) -> None:
        for p in [self.spool_path, *self.dir.glob("incoming-*.tmp"), *self.dir.glob("state-*.tmp")]:
            try:
                p.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------- 再生 (音量を小さく始めて上げる)

def ramp_steps(start: int, end: int, ramp_sec: float, interval: float = 0.5) -> list[tuple[float, int]]:
    """(再生開始から何秒後に, 何%にするか) の並び。start から end まで、ramp_sec かけて直線で上げる。"""
    if ramp_sec <= 0 or end <= start:
        return []
    n = max(1, int(ramp_sec / interval))
    steps = []
    last = start
    for i in range(1, n + 1):
        pct = round(start + (end - start) * i / n)
        if pct != last:
            steps.append((ramp_sec * i / n, pct))
            last = pct
    return steps


class BriefPlayer:
    def __init__(
        self,
        cfg: Config,
        gate: SpeechGate,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        clock: Callable[[], float] = time.monotonic,
        music=None,
    ):
        self.cfg = cfg
        self.gate = gate
        self._run = run
        self._popen = popen
        self._clock = clock
        self.music = music  # 音楽再生中なら、ブリーフの間だけ止めて再開する (v1.4)

    def _set_volume(self, percent: int) -> None:
        cfg = self.cfg
        try:
            self._run(
                ["amixer", "-q", "-c", cfg.mixer_card, "sset", cfg.mixer_control, f"{percent}%"],
                check=True, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("音量を設定できませんでした (そのまま再生します): %s", e)

    def play(
        self,
        path: str | Path,
        precheck: Callable[[], tuple[str, str] | None],
        on_start: Callable[[], None],
    ) -> tuple[str, str]:
        """ほかの発声が終わるのを待ってから再生する。(結果, 詳細) を返す。

        待っている間に状況が変わる (AWAY になった・期限が切れた) ことがあるので、
        鳴らす直前に precheck で、もう一度確かめる。
        """
        with self.gate:
            skip = precheck()
            if skip:
                return skip
            if self.music is not None:
                with self.music.suspended_for_speech():
                    return self._play_and_restore(path, on_start)
            return self._play_and_restore(path, on_start)

    def _play_and_restore(self, path, on_start) -> tuple[str, str]:
        on_start()
        try:
            return self._play_locked(str(path))
        finally:
            # 帰宅の挨拶の音量に戻しておく (挨拶も、鳴らす前に自分で音量をそろえる)
            self._set_volume(self.cfg.volume_percent)

    def _play_locked(self, path: str) -> tuple[str, str]:
        cfg = self.cfg
        steps = ramp_steps(cfg.brief_volume_start_percent, cfg.brief_volume_percent, cfg.brief_volume_ramp_sec)
        self._set_volume(cfg.brief_volume_start_percent if steps else cfg.brief_volume_percent)
        cmd = ["mpg123", "-q"] + (["-a", cfg.audio_device] if cfg.audio_device else []) + [path]
        with tempfile.TemporaryFile() as errf:
            try:
                proc = self._popen(cmd, stdout=subprocess.DEVNULL, stderr=errf)
            except FileNotFoundError:
                return "failed", "mpg123 が見つかりません (sudo apt install mpg123)"
            except OSError as e:
                return "failed", f"mpg123 を起動できません: {e}"
            t0 = self._clock()
            try:
                for offset, pct in steps:
                    remaining = offset - (self._clock() - t0)
                    if remaining > 0:
                        try:
                            proc.wait(timeout=remaining)
                            break  # 短い音声で、もう終わった
                        except subprocess.TimeoutExpired:
                            pass
                    self._set_volume(pct)
                left = max(cfg.brief_max_play_sec - (self._clock() - t0), 0.1)
                try:
                    rc = proc.wait(timeout=left)
                except subprocess.TimeoutExpired:
                    return "failed", f"{cfg.brief_max_play_sec:g} 秒たっても終わらないので止めました"
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            if rc != 0:
                errf.seek(0)
                detail = errf.read().decode("utf-8", "replace").strip()[-200:]
                return "failed", f"mpg123 が失敗しました (終了コード {rc}): {detail}"
        return "played", f"{self._clock() - t0:.0f} 秒"


# ---------------------------------------------------------------- 受け付けと、再生の判断

class BriefService:
    """受け口 (receiver.py) から呼ばれる。HTTP を知らない。(HTTP ステータス, 応答の辞書) を返す。"""

    def __init__(
        self,
        cfg: Config,
        store: BriefStore,
        player: BriefPlayer,
        get_state: Callable[[], str | None],
        now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        clock_ok: Callable[[], bool] = clock_synchronized,
        start_thread: Callable[[Callable[[], None]], None] | None = None,
    ):
        self.cfg = cfg
        self.store = store
        self.player = player
        self._get_state = get_state  # "HOME" / "AWAY" / None (まだ決まっていない)
        self._now = now
        self._clock_ok = clock_ok
        self._start_thread = start_thread or self._spawn
        self._lock = threading.Lock()
        self._active: str | None = None  # 受け付けて、まだ終わっていないブリーフの日付

    @staticmethod
    def _spawn(fn: Callable[[], None]) -> None:
        threading.Thread(target=fn, name="brief-play", daemon=True).start()

    def start(self) -> None:
        """起動時に、前回の途中で止まった分を整理して、結果をログに残す。"""
        with self._lock:
            for date, code, detail in self.store.open():
                self._log_result(code, date, detail)

    # --- ログ ---
    def _log_result(self, code: str, date: str, detail: str = "") -> None:
        level = logging.INFO if code in ("played", "skipped_away", "duplicate") else logging.WARNING
        tail = f" ({detail})" if detail else ""
        log.log(level, "朝ブリーフ結果: %s [%s] 日付=%s%s", RESULT_LABELS[code], code, date, tail)

    # --- 受け付け ---
    def submit(self, meta: BriefMeta, audio: bytes) -> tuple[int, dict]:
        base = {"date": meta.date}
        with self._lock:
            now = self._now()
            rec = self.store.get(meta.date)
            if rec and rec["status"] in BLOCKING:
                self._log_result("duplicate", meta.date, f"前回の状態={rec['status']}")
                return 200, dict(base, status="duplicate", previous=rec["status"],
                                 message="この日付のブリーフは、再生済みか再生中のため、再生しません")
            if self._active is not None:
                self._log_result("not_ready", meta.date, f"ほかのブリーフ ({self._active}) を処理中")
                return 503, dict(base, status="not_ready", reason="busy",
                                 message="ほかのブリーフを処理中です。あとで送り直してください")
            if self.cfg.brief_require_ntp_sync and not self._clock_ok():
                self._log_result("not_ready", meta.date, "Pi の時計が NTP と同期していない")
                return 503, dict(base, status="not_ready", reason="clock_not_synced",
                                 message="Pi の時計がまだ合っていないため、受け付けられません。あとで送り直してください")
            if meta.expires_at <= now:
                self.store.set(meta.date, "expired", meta.expires_at.isoformat(), "受け取った時点で期限切れ")
                self._log_result("expired", meta.date, f"期限 {meta.expires_at.isoformat(timespec='seconds')}")
                return 410, dict(base, status="expired", message="有効期限が過ぎているため、再生しません")
            state = self._get_state()
            if state is None:
                self._log_result("not_ready", meta.date, "在不在がまだ決まっていない (起動直後)")
                return 503, dict(base, status="not_ready", reason="state_unknown",
                                 message="起動直後で在不在が決まっていないため、受け付けられません。あとで送り直してください")
            if state != "HOME":
                self.store.set(meta.date, "skipped_away", meta.expires_at.isoformat(), f"状態={state}")
                self._log_result("skipped_away", meta.date, f"状態={state}。音声は捨てました")
                return 200, dict(base, status="skipped_away", message="在宅判定が AWAY のため、再生しませんでした")
            try:
                path = self.store.write_audio(audio)
                self.store.set(meta.date, "accepted", meta.expires_at.isoformat(), f"{len(audio)} バイト")
            except OSError as e:
                log.exception("音声を保存できませんでした")
                self.store.remove_audio()
                return 500, dict(base, status="error", message=f"Pi に保存できませんでした: {e.strerror or e}")
            self._active = meta.date
            log.info("朝ブリーフを受け付けました: 日付=%s (%d バイト、期限 %s)", meta.date, len(audio),
                     meta.expires_at.isoformat(timespec="seconds"))
        self._start_thread(lambda: self._worker(meta, path))
        return 202, dict(base, status="accepted", message="受け付けました。条件を確かめて再生します")

    # --- 再生 (別スレッド) ---
    def _precheck(self, meta: BriefMeta) -> tuple[str, str] | None:
        if meta.expires_at <= self._now():
            return "expired", "再生の直前に期限が切れた"
        state = self._get_state()
        if state != "HOME":
            return ("skipped_away" if state == "AWAY" else "not_ready"), f"再生の直前の状態={state}。音声は捨てました"
        return None

    def _mark_playing(self, meta: BriefMeta) -> None:
        with self._lock:
            self.store.set(meta.date, "playing", meta.expires_at.isoformat(), "")

    def _worker(self, meta: BriefMeta, path: Path) -> None:
        code, detail = "failed", "内部エラー"
        try:
            code, detail = self.player.play(path, lambda: self._precheck(meta), lambda: self._mark_playing(meta))
        except Exception as e:  # 再生まわりの失敗で、監視を巻き込まない
            log.exception("朝ブリーフの再生中に例外が出ました")
            code, detail = "failed", f"内部エラー: {type(e).__name__}"
        finally:
            with self._lock:
                try:
                    self.store.set(meta.date, code, meta.expires_at.isoformat(), detail)
                except OSError:
                    log.exception("朝ブリーフの結果を記録できませんでした")
                finally:
                    self.store.remove_audio()  # 予定の要約が入った音声は、Pi に残さない
                    self._active = None
                self._log_result(code, meta.date, detail)

    # --- 結果の問い合わせ ---
    def status(self, date: str) -> tuple[int, dict]:
        with self._lock:
            rec = self.store.get(date)
        if rec is None:
            return 404, {"date": date, "status": "unknown", "message": "この日付の記録はありません"}
        return 200, {"date": date, "status": rec["status"], "updated_at": rec["updated_at"],
                     "detail": rec.get("detail", "")}


def build_service(cfg: Config, gate: SpeechGate, get_state: Callable[[], str | None], music=None) -> BriefService:
    now = lambda: datetime.now().astimezone()  # noqa: E731
    service = BriefService(
        cfg, BriefStore(cfg.brief_dir, now), BriefPlayer(cfg, gate, music=music), get_state, now=now
    )
    service.start()
    return service
