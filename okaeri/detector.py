"""iPhone が自宅ネットワークにいるかの観測 (ping)。

観測結果は3値:
  PRESENT: iPhone が応答した
  ABSENT:  iPhone は応答しないが、ネットワーク自体は生きている
  UNKNOWN: ネットワーク自体が落ちている。不在の根拠にしてはいけない
"""

from __future__ import annotations

import enum
import re
import subprocess
from typing import Callable


class Observation(enum.Enum):
    PRESENT = "PRESENT"
    ABSENT = "ABSENT"
    UNKNOWN = "UNKNOWN"


def ping(host: str, timeout_sec: int) -> bool:
    """1回 ping して、応答があれば True。"""
    try:
        result = subprocess.run(
            ["ping", "-c", "1", "-W", str(timeout_sec), host],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_sec + 3,
        )
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def default_gateway() -> str | None:
    """既定のゲートウェイ (ルーター) の IPv4 アドレス。取れなければ None。"""
    try:
        out = subprocess.run(
            ["ip", "-4", "route", "show", "default"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"default via (\d+\.\d+\.\d+\.\d+)", out)
    return m.group(1) if m else None


class PingDetector:
    def __init__(
        self,
        phone_ip: str,
        network_check_host: str = "",
        attempts: int = 3,
        timeout_sec: int = 2,
        ping_fn: Callable[[str, int], bool] = ping,
        gateway_fn: Callable[[], str | None] = default_gateway,
    ):
        self.phone_ip = phone_ip
        self.network_check_host = network_check_host
        self.attempts = attempts
        self.timeout_sec = timeout_sec
        self._ping = ping_fn
        self._gateway = gateway_fn

    def check_host(self) -> str | None:
        """ネットワーク生存確認に使う相手 (設定があればそれ、無ければゲートウェイ)。"""
        return self.network_check_host or self._gateway()

    def phone_reachable(self) -> bool:
        # iPhone はスリープ中に ping を取りこぼすことがあるので、数回試す
        return any(self._ping(self.phone_ip, self.timeout_sec) for _ in range(self.attempts))

    def network_up(self) -> bool:
        host = self.check_host()
        if not host:
            return False
        return any(self._ping(host, self.timeout_sec) for _ in range(self.attempts))

    def observe(self) -> Observation:
        # iPhone が応答すれば、ネットワークが生きていることは自明なので確認を省く
        if self.phone_reachable():
            return Observation.PRESENT
        if self.network_up():
            return Observation.ABSENT
        return Observation.UNKNOWN
