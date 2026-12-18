"""外部コマンド実行の薄いラッパ (テストで差し替えられるようにする)。"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Callable, List, Optional


@dataclass(frozen=True)
class Result:
    rc: int
    out: str = ""
    err: str = ""


# (argv, timeout秒, stdin) -> Result。コマンドが無ければ FileNotFoundError を送出する。
Runner = Callable[[List[str], float, Optional[bytes]], Result]


def run_cmd(argv: List[str], timeout: float, stdin: Optional[bytes] = None) -> Result:
    env = dict(os.environ, LC_ALL="C")
    try:
        cp = subprocess.run(
            argv, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        return Result(rc=-1, err=f"timeout after {timeout}s")
    return Result(
        rc=cp.returncode,
        out=cp.stdout.decode("utf-8", "replace"),
        err=cp.stderr.decode("utf-8", "replace"),
    )
