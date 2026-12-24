"""iPhone の IP を、iPhone 自身からの通知で自動で直す。

iPhone の IP は、共用 Wi-Fi では貸し出しの更新で変わる。`phone_ip` が古くなると、ping が iPhone を見失う。
iPhone が家の Wi-Fi に入るたびに、ショートカットが「いまの IP」を通知に添えて送るので、Pi はそれで ping の相手を直す。

安全のために、受け取った IP は厳しく確かめてから使う (使わないときも、帰宅の通知そのものは止めない):
  - IPv4 の私設アドレス (loopback・link-local・multicast・予約済みは使わない)
  - Pi 自身がつながっている LAN の中にあること (LAN が分からないときは、使わない)
  - LAN の先頭・末尾のアドレス、Pi 自身、ルーターではないこと

直した IP は、再起動しても残す。ただし、config.toml の phone_ip を手で書き換えたときは、そちらが勝つ
(学習した値には、そのときの config の phone_ip を添えて保存しておき、食い違ったら捨てる)。
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable

from .detector import default_gateway

log = logging.getLogger("okaeri")


def local_interfaces() -> list[ipaddress.IPv4Interface]:
    """Pi がつながっている LAN (私設アドレスだけ)。`ip` が使えなければ空。"""
    import subprocess

    try:
        out = subprocess.run(
            ["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=5
        ).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    found = []
    for m in re.finditer(r"inet (\d+\.\d+\.\d+\.\d+/\d+)", out):
        try:
            iface = ipaddress.IPv4Interface(m.group(1))
        except ValueError:
            continue
        ip = iface.ip
        if ip.is_private and not (ip.is_loopback or ip.is_link_local):
            found.append(iface)
    return found


_THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")


def _is_ordinary_private(ip: ipaddress.IPv4Address) -> bool:
    """家の中の端末として、ありえる私設アドレスか (loopback・link-local・multicast・予約済み・0.x.x.x を除く)。"""
    return (ip.is_private and not (ip.is_loopback or ip.is_link_local or ip.is_multicast
                                   or ip.is_unspecified or ip.is_reserved or ip in _THIS_NETWORK))


def check_candidate(
    raw: object,
    interfaces: list[ipaddress.IPv4Interface],
    gateway: str | None,
) -> tuple[str | None, str]:
    """届いた値を使ってよいか。(使う IP か None, 理由) を返す。"""
    if not isinstance(raw, str):
        return None, "not_a_string"
    try:
        ip = ipaddress.IPv4Address(raw.strip())
    except ValueError:
        return None, "not_ipv4"
    if not _is_ordinary_private(ip):
        return None, "not_private"
    if not interfaces:
        return None, "lan_unknown"
    net = next((i.network for i in interfaces if ip in i.network), None)
    if net is None:
        return None, "outside_lan"
    if ip in (net.network_address, net.broadcast_address):
        return None, "not_a_host"
    if any(ip == i.ip for i in interfaces):
        return None, "pi_itself"
    if gateway:
        try:
            if ip == ipaddress.IPv4Address(gateway):
                return None, "gateway"
        except ValueError:
            pass
    return str(ip), "ok"


class PhoneIpKeeper:
    """通知で届いた IP を確かめ、検知器の ping の相手を差し替えて、保存する。"""

    def __init__(
        self,
        detector,
        config_phone_ip: str,
        state_file: str = "",
        interfaces_fn: Callable[[], list[ipaddress.IPv4Interface]] = local_interfaces,
        gateway_fn: Callable[[], str | None] = default_gateway,
    ):
        self.detector = detector
        self.config_phone_ip = config_phone_ip
        self.state_file = state_file
        # 学習済み MAC (IP が変わったときの探し直し用。rediscovery.py)。保存にも含める
        self.phone_mac: str | None = None
        self._interfaces = interfaces_fn
        self._gateway = gateway_fn
        self._lock = threading.Lock()

    def learn_mac(self, mac: str | None) -> None:
        """学習した MAC を覚えて保存する (再起動しても探し直せるように)。"""
        if not mac or mac == self.phone_mac:
            return
        with self._lock:
            self.phone_mac = mac
            self._save(self.detector.phone_ip)

    def offer(self, raw: object) -> str:
        """結果: none (届いていない) / unchanged / updated / rejected。"""
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return "none"
        ip, reason = check_candidate(raw, self._interfaces(), self._gateway())
        if ip is None:
            log.warning("iPhone から届いた IP は使いません (理由: %s)", reason)
            return "rejected"
        with self._lock:
            old = self.detector.phone_ip
            if ip == old:
                return "unchanged"
            self.detector.phone_ip = ip
            self._save(ip)
        log.info("phone_ip を更新しました (%s → %s)", old, ip)
        return "updated"

    def _save(self, ip: str) -> None:
        if not self.state_file:
            return
        data = {
            "phone_ip": ip,
            "config_phone_ip": self.config_phone_ip,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        if self.phone_mac:
            data["phone_mac"] = self.phone_mac
        path = Path(self.state_file)
        try:
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError as e:
            log.warning("更新した phone_ip を保存できませんでした (再起動すると config の値に戻ります): %s", e)


def _load_state(cfg) -> dict | None:
    """学習済み状態 (phone_ip.state)。config の phone_ip が書き換えられていたら捨てる。"""
    path = cfg.phone_ip_state_file
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    # config.toml の phone_ip を書き換えたなら、それが勝つ (学習した値は、古い config を前提にしている)
    if data.get("config_phone_ip") != cfg.phone_ip:
        return None
    return data


def load_phone_mac(cfg) -> str | None:
    """保存済みの学習 MAC。無ければ None (ping が通ったときに学習し直す)。"""
    data = _load_state(cfg)
    if data is None:
        return None
    mac = data.get("phone_mac")
    if isinstance(mac, str) and re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
        return mac
    return None


def resolve_phone_ip(cfg) -> tuple[str, str]:
    """起動時に使う phone_ip。(IP, 由来) を返す。由来は "config" か "learned"。"""
    data = _load_state(cfg)
    if data is None:
        return cfg.phone_ip, "config"
    learned = data.get("phone_ip")
    if not isinstance(learned, str):  # 数値 (5 → 0.0.0.5) などを、アドレスとして受け入れない
        return cfg.phone_ip, "config"
    try:
        ip = ipaddress.IPv4Address(learned)
    except ValueError:
        return cfg.phone_ip, "config"
    if not _is_ordinary_private(ip):
        return cfg.phone_ip, "config"
    return str(ip), "learned"
