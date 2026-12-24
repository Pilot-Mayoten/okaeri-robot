"""iPhone の IP が変わっても、MAC アドレスで探し直す (v1.6)。

背景 (2026-12-24): 帰宅通知に添えられた IP が私設アドレスでなく却下され
(ショートカットの「IP アドレスを取得」が Tailscale 側のアドレスを返したとみられる)、
ping の相手が古い IP のまま残って、30分後に AWAY と誤判定し、朝ブリーフが鳴らなかった。
在宅中に DHCP の貸し出し更新で IP だけ変わる場合も、同じ穴がある (SPEC 13章の既知の制約)。

対策: ping が通っている間に iPhone の MAC アドレスを ARP テーブルから学習しておき、
ping が届かなくなったら、その MAC を持つ端末を LAN の中で探し直す。
iPhone の「プライベートWi-Fiアドレス」がオフ (または固定) なら MAC は変わらない。

探し方は、軽い順に3段:
  1. ARP テーブル (`ip neigh`) に学習済み MAC の行があれば、その IP を候補にする
  2. mDNS のマルチキャスト問い合わせを1回送り、応答した端末の MAC を照合する
  3. サブネット内の各アドレスへ mDNS の問い合わせを1通ずつ送る (ARP 解決が走るので、
     起きている端末は ARP テーブルに載る)。そのあと MAC で照合する

候補は、ping が実際に通ったものだけ採用する (古い ARP 行が残っていても、古い IP には
ping が通らないので誤採用しない)。採用した IP の検証と保存は PhoneIpKeeper が行う。
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import struct
import subprocess
import time
from typing import Callable

from .detector import default_gateway, ping
from .phone_ip import check_candidate, local_interfaces

log = logging.getLogger("okaeri")

MDNS_ADDR = "224.0.0.251"
MDNS_PORT = 5353
# iPhone が応答しやすい問い合わせ。応答の中身は読まず、送信元 IP と ARP の MAC だけ照合する
MDNS_QUERY_NAMES = ("_services._dns-sd._udp.local", "_companion-link._tcp.local")
# 走査するアドレス数の上限。これより広いサブネットでは走査しない (mDNS マルチキャストまで)
MAX_SWEEP_HOSTS = 1024

_MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")


def normalize_mac(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    mac = raw.strip().lower().replace("-", ":")
    return mac if _MAC_RE.match(mac) else None


def parse_neigh(text: str) -> list[tuple[str, str, str]]:
    """`ip -4 neigh show` の出力から (IP, MAC, 状態) を取り出す。MAC の無い行は捨てる。"""
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or "lladdr" not in parts:
            continue
        ip = parts[0]
        mac = normalize_mac(parts[parts.index("lladdr") + 1]) if parts.index("lladdr") + 1 < len(parts) else None
        state = parts[-1].upper()
        if mac and state not in ("FAILED", "INCOMPLETE", "NONE"):
            rows.append((ip, mac, state))
    return rows


def neigh_table() -> list[tuple[str, str, str]]:
    try:
        out = subprocess.run(
            ["ip", "-4", "neigh", "show"], capture_output=True, text=True, timeout=5
        ).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    return parse_neigh(out)


def mac_for_ip(ip: str, neigh_fn: Callable[[], list] = neigh_table) -> str | None:
    for row_ip, mac, _state in neigh_fn():
        if row_ip == ip:
            return mac
    return None


def _mdns_packet(name: str, unicast_response: bool = False) -> bytes:
    qname = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\x00"
    qclass = 0x8001 if unicast_response else 1  # QU ビット: 応答をユニキャストで返すよう頼む
    return struct.pack(">HHHHHH", 0, 0, 1, 0, 0, 0) + qname + struct.pack(">HH", 12, qclass)


def _open_mdns_socket() -> tuple[socket.socket, bool]:
    """(ソケット, 5353番で待ち受けているか)。5353 が取れなければ空きポート+QU ビットで代用する。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", MDNS_PORT))
        return sock, True
    except OSError:
        sock.bind(("", 0))
        return sock, False


def _collect_sources(sock: socket.socket, timeout_sec: float) -> set[str]:
    sources: set[str] = set()
    deadline = time.monotonic() + timeout_sec
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return sources
        sock.settimeout(remaining)
        try:
            _data, addr = sock.recvfrom(4096)
        except (socket.timeout, OSError):
            return sources
        sources.add(addr[0])


def mdns_probe(
    interfaces: list[ipaddress.IPv4Interface], timeout_sec: float = 2.0
) -> set[str]:
    """mDNS マルチキャスト問い合わせに応答した端末の IP 一覧。"""
    sock, on_mdns_port = _open_mdns_socket()
    try:
        for iface in interfaces:
            try:
                sock.setsockopt(
                    socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                    socket.inet_aton(MDNS_ADDR) + socket.inet_aton(str(iface.ip)),
                )
            except OSError:
                pass
        for name in MDNS_QUERY_NAMES:
            try:
                sock.sendto(_mdns_packet(name, unicast_response=not on_mdns_port),
                            (MDNS_ADDR, MDNS_PORT))
            except OSError:
                pass
        return _collect_sources(sock, timeout_sec)
    finally:
        sock.close()


def udp_sweep(
    interfaces: list[ipaddress.IPv4Interface], timeout_sec: float = 2.0
) -> set[str]:
    """サブネット内の各アドレスへ mDNS 問い合わせを1通ずつ送る。

    応答した端末の IP を返す。応答が無くても、送信の前に ARP 解決が走るので、
    起きている端末は ARP テーブルに載る (呼び出し側が MAC で照合する)。
    """
    hosts: list[str] = []
    own = {str(i.ip) for i in interfaces}
    for iface in interfaces:
        net = iface.network
        if net.num_addresses > MAX_SWEEP_HOSTS:
            continue
        for host in net.hosts():
            if str(host) not in own:
                hosts.append(str(host))
    if not hosts:
        return set()
    sock, on_mdns_port = _open_mdns_socket()
    try:
        packet = _mdns_packet(MDNS_QUERY_NAMES[1], unicast_response=not on_mdns_port)
        for i, host in enumerate(hosts):
            try:
                sock.sendto(packet, (host, MDNS_PORT))
            except OSError:
                pass
            if i % 64 == 63:
                time.sleep(0.01)  # 一斉送信で Wi-Fi を詰まらせないよう、少しずつ送る
        return _collect_sources(sock, timeout_sec)
    finally:
        sock.close()


class PhoneRediscoverer:
    """学習済み MAC を持つ端末を探し、ping が通る IP を返す。見つからなければ None。"""

    def __init__(
        self,
        mac: str | None = None,
        interfaces_fn: Callable[[], list] = local_interfaces,
        gateway_fn: Callable[[], str | None] = default_gateway,
        neigh_fn: Callable[[], list] = neigh_table,
        mdns_fn: Callable[[list], set] = mdns_probe,
        sweep_fn: Callable[[list], set] = udp_sweep,
        ping_fn: Callable[[str, int], bool] = ping,
        ping_timeout_sec: int = 2,
    ):
        self.mac = normalize_mac(mac)
        self._interfaces = interfaces_fn
        self._gateway = gateway_fn
        self._neigh = neigh_fn
        self._mdns = mdns_fn
        self._sweep = sweep_fn
        self._ping = ping_fn
        self._ping_timeout_sec = ping_timeout_sec

    def learn_mac(self, ip: str) -> str | None:
        """ping が通っている IP の MAC を学習する。学習できたら MAC を返す。"""
        mac = mac_for_ip(ip, self._neigh)
        if mac and mac != self.mac:
            self.mac = mac
            log.info("iPhone の MAC アドレスを学習しました (IP が変わっても探し直せます)")
        return self.mac

    def _candidates_from_neigh(self) -> list[str]:
        # 新しい行 (REACHABLE 等) を古い行 (STALE) より先に試す
        rows = [(ip, state) for ip, mac, state in self._neigh() if mac == self.mac]
        rows.sort(key=lambda r: r[1] == "STALE")
        return [ip for ip, _state in rows]

    def _try(self, candidates: list[str], interfaces, gateway) -> str | None:
        seen = set()
        for raw in candidates:
            if raw in seen:
                continue
            seen.add(raw)
            ip, _reason = check_candidate(raw, interfaces, gateway)
            if ip and self._ping(ip, self._ping_timeout_sec):
                return ip
        return None

    def find(self, sweep: bool = True) -> str | None:
        if not self.mac:
            return None
        interfaces = self._interfaces()
        if not interfaces:
            return None
        gateway = self._gateway()

        # 1. ARP テーブルに残っている行
        found = self._try(self._candidates_from_neigh(), interfaces, gateway)
        if found:
            return found

        # 2. mDNS マルチキャスト (1パケット)。応答元の MAC を照合する
        try:
            sources = self._mdns(interfaces)
        except Exception:
            log.exception("mDNS 問い合わせで例外が出ました (探し直しは続けます)")
            sources = set()
        if sources:
            by_mac = self._candidates_from_neigh()
            found = self._try([ip for ip in by_mac if ip in sources], interfaces, gateway)
            if found:
                return found

        # 3. サブネット走査 (ARP 解決でテーブルを温める)
        if sweep:
            try:
                self._sweep(interfaces)
            except Exception:
                log.exception("サブネット走査で例外が出ました")
                return None
            return self._try(self._candidates_from_neigh(), interfaces, gateway)
        return None
