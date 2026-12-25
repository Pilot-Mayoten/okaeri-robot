"""朝ブリーフの受け口 (HTTP)。

127.0.0.1 だけで待ち受ける。tailnet からは、`tailscale serve` が HTTPS (MagicDNS 名) で
中継するので、tailnet の外には出ない。Pi の LAN (自宅 Wi-Fi) からも届かない。
認証トークン (Authorization: Bearer) で、さらに守る。

  POST /okaeri/v1/brief          音声 (mp3) を送る。ヘッダは docs/muse-brief-api.md を参照
  GET  /okaeri/v1/brief/<日付>   その日のブリーフの結果を聞く (要トークン)
  POST /okaeri/v1/arrived        iPhone が「家の Wi-Fi に入った」と知らせる (arrive_token)。本文は空でも、{"phone_ip": "..."} でもよい
  GET  /okaeri/v1/health         疎通確認 (トークン不要。中身は何も返さない)
  GET  /okaeri/v1/music/status   音楽の状態 (v1.5)
  GET  /okaeri/v1/music/library  アルバムと曲の一覧 (v1.5)
  POST /okaeri/v1/music/command  音楽の操作 {"action": "play", "params": {...}} (v1.5)
  POST /okaeri/v1/music/pair     スペース初回接続のペアリング {"code": "12345678"} (v1.5)
  GET  /music                    Pi 自身が出す音楽操作ページ (v1.7)

音楽 API の認証は、Muse 用 brief_token、ペアリング済みトークン、または
許可 Origin (Pi 自身の操作ページからの同一オリジンも含む) +
tailscale serve が付ける Tailscale ユーザー情報のどれか。
ブラウザからの POST には X-Okaeri-Music: 1 も必要 (CSRF 対策)。
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import urlsplit

from .brief import BriefService, RequestError, looks_like_mp3, parse_meta
from .config import Config
from .music_ui import MUSIC_UI_HTML

log = logging.getLogger("okaeri")

LISTEN_HOST = "127.0.0.1"  # 固定。ここを変えると tailnet の外に出てしまうので、設定項目にしない
BRIEF_PATH = "/okaeri/v1/brief"
ARRIVED_PATH = "/okaeri/v1/arrived"
HEALTH_PATH = "/okaeri/v1/health"
ARRIVED_MAX_BODY = 1024  # 通知の本文は IP だけ。大きなものは受け付けない
MUSIC_STATUS_PATH = "/okaeri/v1/music/status"
MUSIC_LIBRARY_PATH = "/okaeri/v1/music/library"
MUSIC_COMMAND_PATH = "/okaeri/v1/music/command"
MUSIC_PAIR_PATH = "/okaeri/v1/music/pair"
MUSIC_PATHS = {MUSIC_STATUS_PATH, MUSIC_LIBRARY_PATH, MUSIC_COMMAND_PATH, MUSIC_PAIR_PATH}
MUSIC_MAX_BODY = 16384
MUSIC_UI_PATH = "/music"
STATUS_RE = re.compile(r"^/okaeri/v1/brief/(\d{4}-\d{2}-\d{2})$")


def origin_allowed(origin: str, allowed_origins: str) -> bool:
    """Origin が許可リストにあるか。https://*.example.com はサブドメイン全体を許可する。"""
    if not origin:
        return False
    parsed = urlsplit(origin)
    if parsed.scheme not in ("https", "http", "hatch-spaces") or not parsed.hostname or parsed.path not in ("", "/"):
        return False
    origin_host = parsed.hostname.lower()
    for pattern in (part.strip() for part in allowed_origins.split(",")):
        if not pattern:
            continue
        expected = urlsplit(pattern)
        if expected.scheme != parsed.scheme or not expected.hostname:
            continue
        expected_host = expected.hostname.lower()
        if expected_host.startswith("*."):
            suffix = expected_host[1:]  # .example.com
            if origin_host.endswith(suffix) and origin_host != suffix[1:]:
                return True
        elif origin_host == expected_host:
            # ポート指定があるパターンだけポートも比べる
            if expected.port is None or expected.port == parsed.port:
                return True
    return False


def extract_phone_ip(body: bytes) -> object:
    """通知の本文から、iPhone の IP を取り出す。なければ None。値の検査は、受け取る側 (phone_ip.py) がする。

    JSON オブジェクトの "phone_ip"、または本文が IP だけの文字列、のどちらでもよい。
    読めない本文でも、例外にはしない (帰宅の通知そのものは止めないため)。
    """
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return text  # JSON ではない: 本文そのものを候補にする (IP でなければ、検査で捨てられる)
    if isinstance(data, dict):
        return data.get("phone_ip")
    return data if isinstance(data, str) else None


class BriefServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(
    service: BriefService | None,
    token: str,
    max_bytes: int,
    *,
    arrive_token: str = "",
    on_phone_arrived: Callable[[object], tuple[str, str, str]] | None = None,
    music=None,
    music_allowed_origins: str = "",
) -> type[BaseHTTPRequestHandler]:
    token_bytes = token.encode("utf-8")
    arrive_token_bytes = arrive_token.encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # Expect: 100-continue に答えられるように
        server_version = "okaeri"
        sys_version = ""
        timeout = 30  # 送信が止まったまま居座られないように

        def log_message(self, fmt, *args):  # アクセスログは通常の記録に混ぜない
            log.debug("朝ブリーフ HTTP: " + fmt, *args)

        # --- 応答 ---
        def _send(self, status: int, body: dict, headers: dict | None = None) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            if status == 503:
                self.send_header("Retry-After", "60")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _error(self, status: int, code: str, message: str, headers: dict | None = None) -> None:
            self._send(status, {"status": code, "message": message}, headers=headers)

        def _send_empty(self, status: int, headers: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()

        def _send_html(self, status: int, html: str) -> None:
            data = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            # ページ自身の埋め込み CSS / JS と同一オリジンの API だけを許可する
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'unsafe-inline'; "
                "style-src 'unsafe-inline'; connect-src 'self'; "
                "base-uri 'none'; form-action 'none'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, location: str) -> None:
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()

        def _authorized(self, expected: bytes | None = None) -> bool:
            expected = token_bytes if expected is None else expected
            scheme, _, value = self.headers.get("Authorization", "").partition(" ")
            # 空のトークン (その機能を使わない設定) には、何を送られても通さない
            ok = bool(expected) and scheme.lower() == "bearer" and hmac.compare_digest(
                value.strip().encode("utf-8"), expected
            )
            if not ok:
                # 理由 (無い・違う) は区別せず、トークンの値も書かない
                log.warning("受け口: 認証に失敗しました (%s %s)", self.command, urlsplit(self.path).path)
            return ok

        def _bearer_value(self) -> str:
            scheme, _, value = self.headers.get("Authorization", "").partition(" ")
            return value.strip() if scheme.lower() == "bearer" else ""

        def _cors_headers(self) -> dict:
            origin = self.headers.get("Origin", "")
            if not origin_allowed(origin, music_allowed_origins):
                return {}
            return {
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type, X-Okaeri-Music",
                "Access-Control-Max-Age": "600",
                "Vary": "Origin",
            }

        def _same_origin_request(self) -> bool:
            """Pi 自身の操作ページ (/music) からの同一オリジン通信か。

            Origin のホストが Host と一致するか、ブラウザが付ける
            Sec-Fetch-Site: same-origin か、Referer のホストが Host と一致すれば
            同一オリジンとみなす。ホスト名は設定に書かず、届いた Host と比べるだけ
            なので、tailnet 名が変わってもそのまま使える。他サイトからの通信は
            Origin が Host と一致しないので、ここでは通らない (CSRF 対策は
            POST の X-Okaeri-Music ヘッダと合わせて従来どおり)。
            """
            host = self.headers.get("Host", "").strip().lower()
            if not host:
                return False
            try:
                host_parsed = urlsplit("//" + host)
                host_name = host_parsed.hostname
                host_port = host_parsed.port
            except ValueError:
                return False
            if not host_name:
                return False
            if self.headers.get("Sec-Fetch-Site", "").strip().lower() == "same-origin":
                return True
            for header in ("Origin", "Referer"):
                value = self.headers.get(header, "").strip()
                if not value:
                    continue
                try:
                    parsed = urlsplit(value)
                    port = parsed.port
                except ValueError:
                    continue
                if parsed.scheme not in ("https", "http") or not parsed.hostname:
                    continue
                if parsed.hostname.lower() != host_name:
                    continue
                # ポートは、省略時は scheme の既定ポートとして比べる
                origin_port = port if port is not None else (443 if parsed.scheme == "https" else 80)
                expected_port = host_port if host_port is not None else origin_port
                if origin_port == expected_port:
                    return True
            return False

        def _music_authorized(self, *, post: bool = False) -> bool:
            if music is None:
                return False
            bearer = self._bearer_value()
            # Muse のカスタムコネクタ (brief_token) はブラウザではないので Origin 不要
            if bearer and token_bytes and hmac.compare_digest(bearer.encode("utf-8"), token_bytes):
                return True
            origin = self.headers.get("Origin", "")
            identity_present = bool(
                self.headers.get("Tailscale-User-Login", "").strip()
                or self.headers.get("Tailscale-User-Name", "").strip()
            )
            ok = False
            if origin_allowed(origin, music_allowed_origins) or self._same_origin_request():
                if not post or self.headers.get("X-Okaeri-Music", "") == "1":
                    if bearer and music.verify_token(bearer):
                        ok = True
                    else:
                        # tailscale serve 経由の本人端末。ヘッダは serve が付け直す前提で、
                        # 受け口自体は 127.0.0.1 だけなので LAN から偽装して届く経路はない
                        ok = identity_present
            if not ok:
                # 値は出さず、接続できない原因の切り分けに必要な有無だけ残す
                log.warning(
                    "音楽 API: 認証に失敗しました (%s %s origin=%r identity=%s bearer=%s custom_header=%s)",
                    self.command, urlsplit(self.path).path, origin,
                    identity_present, bool(bearer),
                    self.headers.get("X-Okaeri-Music", "") == "1",
                )
            return ok

        def _music_error(self, status: int, code: str, message: str) -> None:
            self._error(status, code, message, headers=self._cors_headers())

        # --- ルーティング ---
        def do_OPTIONS(self) -> None:
            path = urlsplit(self.path).path
            headers = self._cors_headers()
            if path in MUSIC_PATHS:
                log.info(
                    "音楽 API: CORS preflight (%s origin=%r allowed=%s)",
                    path, self.headers.get("Origin", ""), bool(headers),
                )
            if path in MUSIC_PATHS and headers:
                return self._send_empty(204, headers=headers)
            return self._error(404, "not_found", "このパスはありません")

        def do_GET(self) -> None:
            try:
                path = urlsplit(self.path).path
                if path == "/":
                    return self._redirect(MUSIC_UI_PATH)
                if path in (MUSIC_UI_PATH, MUSIC_UI_PATH + "/"):
                    # ページ自体に秘密は無い (API 側で認証する)。tailnet の外からは
                    # tailscale serve の時点で届かない
                    return self._send_html(200, MUSIC_UI_HTML)
                if path == HEALTH_PATH:
                    return self._send(200, {"ok": True})
                if path in (MUSIC_STATUS_PATH, MUSIC_LIBRARY_PATH):
                    if music is None:
                        return self._music_error(503, "music_disabled", "音楽管理は有効になっていません")
                    if not self._music_authorized():
                        return self._music_error(401, "unauthorized", "音楽 API の認証に失敗しました")
                    body = music.status() if path == MUSIC_STATUS_PATH else music.library()
                    return self._send(200, body, headers=self._cors_headers())
                m = STATUS_RE.match(path) if service is not None else None
                if not m:
                    return self._error(404, "not_found", "このパスはありません")
                if not self._authorized():
                    return self._error(401, "unauthorized", "認証に失敗しました")
                self._send(*service.status(m.group(1)))
            except Exception:
                log.exception("朝ブリーフの受け口で例外が出ました")
                self._error(500, "error", "Pi の内部エラーです")

        def do_POST(self) -> None:
            try:
                self._post()
            except Exception:
                log.exception("朝ブリーフの受け口で例外が出ました")
                try:
                    self._error(500, "error", "Pi の内部エラーです")
                except OSError:
                    pass

        def _post(self) -> None:
            path = urlsplit(self.path).path
            if path in (MUSIC_COMMAND_PATH, MUSIC_PAIR_PATH):
                return self._music_post(path)
            if path == ARRIVED_PATH and on_phone_arrived is not None:
                return self._arrived()
            if path != BRIEF_PATH or service is None:
                return self._error(404, "not_found", "このパスはありません")
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                return self._error(411, "length_required", "Content-Length が必要です (chunked は使えません)")
            raw_len = self.headers.get("Content-Length", "")
            if not raw_len.isdigit():
                return self._error(411, "length_required", "Content-Length が必要です")
            length = int(raw_len)
            if length > max_bytes:
                return self._error(413, "too_large", f"音声が大きすぎます (上限 {max_bytes} バイト)")
            body = self.rfile.read(length)
            if len(body) != length:
                return self._error(400, "bad_body", "音声を最後まで受け取れませんでした")
            # 認証は、本文を読んでから確かめる (先に答えると、送信中の相手に接続が切れたように見えるため)
            if not self._authorized():
                return self._error(401, "unauthorized", "認証に失敗しました")
            try:
                meta = parse_meta(self.headers.get)
            except RequestError as e:
                log.warning("朝ブリーフ: リクエストが正しくありません: %s", e.message)
                return self._error(e.http_status, e.code, e.message)
            if not looks_like_mp3(body):
                log.warning("朝ブリーフ: mp3 ではないデータが届きました (日付=%s)", meta.date)
                return self._error(415, "not_mp3", "mp3 の音声ではありません")
            self._send(*service.submit(meta, body))

        def _music_post(self, path: str) -> None:
            if music is None:
                return self._music_error(503, "music_disabled", "音楽管理は有効になっていません")
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                return self._music_error(411, "length_required", "Content-Length が必要です")
            raw_len = self.headers.get("Content-Length", "")
            if not raw_len.isdigit():
                return self._music_error(411, "length_required", "Content-Length が必要です")
            length = int(raw_len)
            if length > MUSIC_MAX_BODY:
                return self._music_error(413, "too_large", "音楽 API の本文が大きすぎます")
            body = self.rfile.read(length)
            if len(body) != length:
                return self._music_error(400, "bad_body", "本文を最後まで受け取れませんでした")
            try:
                data = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, ValueError):
                return self._music_error(400, "bad_json", "JSON として読めませんでした")
            if not isinstance(data, dict):
                return self._music_error(400, "bad_json", "JSON オブジェクトで送ってください")
            if path == MUSIC_PAIR_PATH:
                # ペアリングコード自体が秘密なので、Tailscale ユーザー情報は必須にしない。
                # ただし許可 Origin とカスタムヘッダは必須 (CSRF 対策)。
                origin = self.headers.get("Origin", "")
                if not origin_allowed(origin, music_allowed_origins) or self.headers.get("X-Okaeri-Music", "") != "1":
                    return self._music_error(401, "unauthorized", "ペアリングの認証に失敗しました")
                token_value = music.pair(data.get("code"))
                if not token_value:
                    return self._music_error(401, "pairing_failed", "ペアリングコードが違うか、期限切れです")
                return self._send(200, {"ok": True, "token": token_value}, headers=self._cors_headers())
            if not self._music_authorized(post=True):
                return self._music_error(401, "unauthorized", "音楽 API の認証に失敗しました")
            action = data.get("action")
            if not isinstance(action, str):
                return self._music_error(400, "bad_action", "action が必要です")
            params = data.get("params")
            if params is None:
                params = {k: v for k, v in data.items() if k != "action"}
            try:
                status = music.command(action, params)
            except ValueError as e:
                return self._music_error(400, "bad_command", str(e))
            return self._send(200, status, headers=self._cors_headers())

        def _arrived(self) -> None:
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                return self._error(411, "length_required", "Content-Length が必要です (chunked は使えません)")
            raw_len = self.headers.get("Content-Length", "0") or "0"  # 本文なしの POST でもよい
            if not raw_len.isdigit() or int(raw_len) > ARRIVED_MAX_BODY:
                return self._error(413, "too_large", f"本文が大きすぎます (上限 {ARRIVED_MAX_BODY} バイト)")
            # 先に読み切る (認証の答えを先に返すと、送信中の相手に接続が切れたように見えるため)
            body = self.rfile.read(int(raw_len))
            if not self._authorized(arrive_token_bytes):
                return self._error(401, "unauthorized", "認証に失敗しました")
            status, reason, ip_status = on_phone_arrived(extract_phone_ip(body))
            log.info("iPhone からの帰宅通知: %s (%s) phone_ip=%s", status, reason, ip_status)
            self._send(200, {"status": status, "reason": reason, "phone_ip": ip_status})

    return Handler


def start_receiver(
    cfg: Config,
    service: BriefService | None,
    on_phone_arrived: Callable[[object], tuple[str, str, str]] | None = None,
    music=None,
) -> BriefServer | None:
    """受け口を別スレッドで始める。始められなくても、帰宅の挨拶 (v1) は続けるので None を返すだけ。"""
    try:
        handler = make_handler(
            service,
            cfg.brief_token,
            cfg.brief_max_bytes,
            arrive_token=cfg.arrive_token,
            on_phone_arrived=on_phone_arrived,
            music=music,
            music_allowed_origins=cfg.music_allowed_origins,
        )
        server = BriefServer((LISTEN_HOST, cfg.brief_port), handler)
    except OSError as e:
        log.error("受け口を始められません (ポート %s): %s。帰宅の挨拶は続けます", cfg.brief_port, e)
        return None
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5},
                     name="brief-receiver", daemon=True).start()
    log.info("受け口を始めました (%s:%s。tailscale serve で公開します)", LISTEN_HOST, server.server_address[1])
    return server
