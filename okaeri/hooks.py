"""帰宅時のフック。

on_arrive_home() は「帰宅が確定した瞬間に 1 回だけ」呼ばれる。
(起動直後・出発時・在宅中・ネットワーク断では呼ばれない。)

v2 (照明・エアコンの赤外線操作) はここに足す。v1 は音声再生だけ。
例外はここで握りつぶさなくてよい (呼び出し側が記録して、検知ループは止めない)。
"""

from __future__ import annotations

import logging
from typing import Callable

log = logging.getLogger("okaeri.hooks")


def on_arrive_home(speak: Callable[[], bool]) -> None:
    ok = speak()
    log.info("発声 %s", "完了" if ok else "失敗")
    # TODO(v2): ここに照明・エアコンの赤外線操作を足す
