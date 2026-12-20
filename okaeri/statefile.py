"""在宅/不在の状態を、ファイルに残して、再起動をまたいで引き継ぐ。

再起動の直後は、iPhone がスリープ中で、しばらく応答しないことがある。以前は、起動後60秒 (startup_settle_sec) 見えないと
「不在」を初期状態にしてしまい、そのあと iPhone が応答すると、在宅のまま「帰宅」と判定して喋ってしまった。
前回の状態を引き継げば、再起動のたびに在不在を当て直さなくて済む。

ファイルが無い・壊れている・読めないときは、引き継がない (従来どおり、起動後の観測で初期状態を決める)。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path

from .tracker import State

log = logging.getLogger("okaeri")


def load_state(path: str) -> State | None:
    """前回の状態。引き継げなければ None。"""
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning("前回の状態を読めませんでした (引き継ぎません): %s", e)
        return None
    value = data.get("state") if isinstance(data, dict) else None
    if value in (State.HOME.value, State.AWAY.value):
        return State(value)
    log.warning("前回の状態のファイルの中身が正しくありません (引き継ぎません)")
    return None


def save_state(path: str, state: State) -> None:
    """状態を保存する。失敗しても例外にしない (監視を止めないため)。"""
    if not path:
        return
    data = {"state": state.value, "saved_at": datetime.now().isoformat(timespec="seconds")}
    p = Path(path)
    try:
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, p)
    except OSError as e:
        log.warning("状態を保存できませんでした (再起動すると、引き継げません): %s", e)
