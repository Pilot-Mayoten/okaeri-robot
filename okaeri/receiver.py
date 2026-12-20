"""朝ブリーフの受け口 (HTTP)。

127.0.0.1 だけで待ち受ける。tailnet からは、`tailscale serve` が HTTPS (MagicDNS 名) で
中継するので、tailnet の外には出ない。Pi の LAN (自宅 Wi-Fi) からも届かない。
認証トークン (Authorization: Bearer) で、さらに守る。

  POST /okaeri/v1/brief          音声 (mp3) を送る。ヘッダは docs/muse-brief-api.md を参照
  GET  /okaeri/v1/brief/<日付>   その日のブリーフの結果を聞く (要トークン)
  POST /okaeri/v1/arrived        iPhone が「家の Wi-Fi に入った」と知らせる (arrive_token)。本文は空でも、{"phone_ip": "..."} でもよい
  GET  /okaeri/v1/health         疎通確認 (トークン不要。中身は何も返さない)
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

log = logging.getLogger("okaeri")

LISTEN_HOST = "127.0.0.1"  # 固定。ここを変えると tailnet の外に出てしまうので、設定項目にしない
BRIEF_PATH = "/okaeri/v1/brief"
ARRIVED_PATH = "/okaeri/v1/arrived"
HEALTH_PATH = "/okaeri/v1/health"
ARRIVED_MAX_BODY = 1024  # 通知の本文は IP だけ。大きなものは受け付けない
STATUS_RE = re.compile(r"^/okaeri/v1/brief/(\d{4}-\d{2}-\d{2})$")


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

        def _error(self, status: int, code: str, message: str) -> None:
            self._send(status, {"status": code, "message": message})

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

        # --- ルーティング ---
        def do_GET(self) -> None:
            try:
                path = urlsplit(self.path).path
                if path == HEALTH_PATH:
                    return self._send(200, {"ok": True})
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
) -> BriefServer | None:
    """受け口を別スレッドで始める。始められなくても、帰宅の挨拶 (v1) は続けるので None を返すだけ。"""
    try:
        handler = make_handler(
            service,
            cfg.brief_token,
            cfg.brief_max_bytes,
            arrive_token=cfg.arrive_token,
            on_phone_arrived=on_phone_arrived,
        )
        server = BriefServer((LISTEN_HOST, cfg.brief_port), handler)
    except OSError as e:
        log.error("受け口を始められません (ポート %s): %s。帰宅の挨拶は続けます", cfg.brief_port, e)
        return None
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5},
                     name="brief-receiver", daemon=True).start()
    log.info("受け口を始めました (%s:%s。tailscale serve で公開します)", LISTEN_HOST, server.server_address[1])
    return server
