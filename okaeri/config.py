"""設定ファイル (INI) の読み込みと検証。

形式に INI を選んだ理由: Raspberry Pi OS の旧版 (Python 3.9) には標準の TOML
パーサ (tomllib, 3.11+) が無く、標準ライブラリだけで読めてコメントも書ける形式のため。

typo による「意図しないデフォルト値での動作」を避けるため、未知のセクション・キーはエラーにする。
"""

from __future__ import annotations

import configparser
import ipaddress
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Tuple, TypeVar

T = TypeVar("T")


class ConfigError(Exception):
    pass


# (セクション, キー) -> 既定値 (文字列)。phone.ip だけは既定値なしの必須項目。
DEFAULTS: Dict[Tuple[str, str], str] = {
    ("detection", "poll_interval_sec"): "20",
    ("detection", "away_threshold_sec"): "600",
    ("detection", "arrive_confirm_count"): "2",
    ("detection", "ping_count"): "3",
    ("detection", "ping_timeout_sec"): "2",
    ("detection", "gateway_ip"): "",
    ("detection", "startup_grace_sec"): "120",
    ("audio", "greeting_text"): "おかえりなさい！",
    ("audio", "audio_file"): "okaeri.mp3",
    ("audio", "alsa_device"): "plughw:CARD=Headphones,DEV=0",
    ("audio", "mixer_card"): "Headphones",
    ("audio", "mixer_control"): "Headphones",
    ("audio", "volume_percent"): "50",
    ("audio", "play_timeout_sec"): "30",
    ("audio", "openjtalk_dict"): "/var/lib/mecab/dic/open-jtalk/naist-jdic",
    ("audio", "openjtalk_voice"):
        "/usr/share/hts-voice/nitech-jp-atr503-m001/nitech_jp_atr503_m001.htsvoice",
    ("logging", "level"): "INFO",
    ("logging", "file"): "/var/log/okaeri-robot/okaeri.log",
    ("logging", "max_bytes"): "1000000",
    ("logging", "backup_count"): "5",
    ("logging", "heartbeat_interval_sec"): "1800",
}
REQUIRED = {("phone", "ip")}
KNOWN = set(DEFAULTS) | REQUIRED


@dataclass(frozen=True)
class Config:
    phone_ip: str
    gateway_ip: str  # "" = デフォルトルートから自動検出
    poll_interval_sec: float
    away_threshold_sec: float
    arrive_confirm_count: int
    ping_count: int
    ping_timeout_sec: int
    startup_grace_sec: float
    greeting_text: str
    audio_file: Path
    alsa_device: str
    mixer_card: str
    mixer_control: str
    volume_percent: int
    play_timeout_sec: float
    openjtalk_dict: str
    openjtalk_voice: str
    log_level: str
    log_file: str  # "" = ファイルには書かない (stdout/journald のみ)
    log_max_bytes: int
    log_backup_count: int
    heartbeat_interval_sec: float

    @property
    def max_gap_sec(self) -> float:
        """これ以上観測の間隔が空いたら連続性を切る (1回の観測にかかる時間の余裕を含む)。"""
        return self.poll_interval_sec * 3 + 60


def _convert(key: str, raw: str, fn: Callable[[str], T]) -> T:
    try:
        return fn(raw.strip())
    except ValueError:
        raise ConfigError(f"{key} の値が不正です: {raw!r}")


def _ipv4(raw: str) -> str:
    return str(ipaddress.IPv4Address(raw))


def load(path: str) -> Config:
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"設定ファイルが見つかりません: {p}")

    parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
    parser.optionxform = str.lower  # type: ignore[assignment]
    try:
        with p.open(encoding="utf-8") as f:
            parser.read_file(f)
    except (configparser.Error, UnicodeDecodeError) as e:
        raise ConfigError(f"設定ファイルを読めません: {e}")

    for section in parser.sections():
        for key in parser[section]:
            if (section, key) not in KNOWN:
                raise ConfigError(f"未知の設定項目です: [{section}] {key} (typo ではありませんか)")

    def get(section: str, key: str) -> str:
        if parser.has_option(section, key):
            return parser.get(section, key)
        if (section, key) in REQUIRED:
            raise ConfigError(f"必須項目がありません: [{section}] {key}")
        return DEFAULTS[(section, key)]

    def num(section: str, key: str, fn: Callable[[str], T], lo: float, hi: float = float("inf")) -> T:
        v = _convert(f"[{section}] {key}", get(section, key), fn)
        if not (lo <= v <= hi):  # type: ignore[operator]
            raise ConfigError(f"[{section}] {key} は {lo} 以上 {hi} 以下にしてください: {v}")
        return v

    phone_raw = get("phone", "ip").strip()
    if not phone_raw:
        raise ConfigError("[phone] ip が空です。iPhone の固定IP (DHCP予約) を設定してください")
    phone_ip = _convert("[phone] ip", phone_raw, _ipv4)

    gw_raw = get("detection", "gateway_ip").strip()
    gateway_ip = _convert("[detection] gateway_ip", gw_raw, _ipv4) if gw_raw else ""

    poll = num("detection", "poll_interval_sec", float, 1)
    away = num("detection", "away_threshold_sec", float, 1)
    if away < poll:
        raise ConfigError("[detection] away_threshold_sec は poll_interval_sec 以上にしてください")

    level = get("logging", "level").strip().upper()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise ConfigError(f"[logging] level が不正です: {level}")

    greeting = get("audio", "greeting_text").strip()
    if not greeting:
        raise ConfigError("[audio] greeting_text が空です")

    base = p.resolve().parent
    audio_file = Path(get("audio", "audio_file").strip())
    if not audio_file.is_absolute():
        audio_file = base / audio_file  # 相対パスは設定ファイルのあるディレクトリ基準

    return Config(
        phone_ip=phone_ip,
        gateway_ip=gateway_ip,
        poll_interval_sec=poll,
        away_threshold_sec=away,
        arrive_confirm_count=num("detection", "arrive_confirm_count", int, 1, 20),
        ping_count=num("detection", "ping_count", int, 1, 10),
        ping_timeout_sec=num("detection", "ping_timeout_sec", int, 1, 10),
        startup_grace_sec=num("detection", "startup_grace_sec", float, 0),
        greeting_text=greeting,
        audio_file=audio_file,
        alsa_device=get("audio", "alsa_device").strip(),
        mixer_card=get("audio", "mixer_card").strip(),
        mixer_control=get("audio", "mixer_control").strip(),
        volume_percent=num("audio", "volume_percent", int, 0, 100),
        play_timeout_sec=num("audio", "play_timeout_sec", float, 1),
        openjtalk_dict=get("audio", "openjtalk_dict").strip(),
        openjtalk_voice=get("audio", "openjtalk_voice").strip(),
        log_level=level,
        log_file=get("logging", "file").strip(),
        log_max_bytes=num("logging", "max_bytes", int, 10_000),
        log_backup_count=num("logging", "backup_count", int, 0, 100),
        heartbeat_interval_sec=num("logging", "heartbeat_interval_sec", float, 0),
    )
