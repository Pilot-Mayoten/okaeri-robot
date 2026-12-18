"""iPhone の在不在を観測する (ping)。

観測結果は 3 値:
  PRESENT : iPhone が ping に応答した
  ABSENT  : iPhone は応答しないが、ゲートウェイ (ルーター) は応答する = ネットワークは生きている
  UNKNOWN : ゲートウェイにも届かない / ゲートウェイが分からない / コマンド失敗
            => 「ネットワーク自体が落ちている」とみなし、在不在の判断材料にしない

判断に迷う場合は必ず UNKNOWN 側に倒す (UNKNOWN は状態を変えず、喋らない)。
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from .config import Config
from .detector import Obs
from .proc import Runner, run_cmd

log = logging.getLogger("okaeri.probe")

_DEFAULT_ROUTE = re.compile(r"^default\s+via\s+(\d+\.\d+\.\d+\.\d+)\b", re.MULTILINE)


class Prober:
    def __init__(self, cfg: Config, runner: Runner = run_cmd) -> None:
        self.cfg = cfg
        self.runner = runner

    def ping(self, ip: str) -> bool:
        """ping_count 回のうち1回でも応答があれば True (iPhone のスリープ時の取りこぼし対策)。"""
        c = self.cfg
        argv = ["ping", "-n", "-q", "-c", str(c.ping_count), "-W", str(c.ping_timeout_sec), ip]
        timeout = c.ping_count + c.ping_timeout_sec + 5
        return self.runner(argv, timeout, None).rc == 0

    def gateway(self) -> Optional[str]:
        if self.cfg.gateway_ip:
            return self.cfg.gateway_ip
        res = self.runner(["ip", "-4", "route", "show", "default"], 5, None)
        if res.rc != 0:
            return None
        m = _DEFAULT_ROUTE.search(res.out)
        return m.group(1) if m else None

    def observe(self) -> Obs:
        if self.ping(self.cfg.phone_ip):
            return Obs.PRESENT
        gw = self.gateway()
        if gw is None:
            log.debug("デフォルトルートが無い")
            return Obs.UNKNOWN
        if self.ping(gw):
            return Obs.ABSENT
        log.debug("ゲートウェイ %s に届かない", gw)
        return Obs.UNKNOWN
