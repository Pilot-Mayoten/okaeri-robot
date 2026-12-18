"""設定ファイル (TOML) の読み込みと検証。

設定は config.toml 1つにまとめる。実設定 (IP 等) はリポジトリに入れず、
config.example.toml をコピーして使う。
"""

from __future__ import annotations

import ipaddress
import tomllib
from dataclasses import MISSING, dataclass, fields, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT / "config.toml"


class ConfigError(Exception):
    """設定の誤り。メッセージはそのままユーザーに見せる。"""


@dataclass(frozen=True)
class Config:
    # --- 検知 ---
    phone_ip: str
    network_check_host: str = ""
    poll_interval_sec: float = 20.0
    away_threshold_sec: float = 600.0
    arrive_confirm_count: int = 2
    startup_settle_sec: float = 60.0
    ping_attempts: int = 3
    ping_timeout_sec: int = 2
    # --- 音声 ---
    greeting_text: str = "おかえりなさい！"
    audio_file: str = "okaeri.mp3"
    audio_device: str = "plughw:CARD=Headphones,DEV=0"
    volume_percent: int = 80
    mixer_card: str = "Headphones"
    mixer_control: str = "PCM"
    open_jtalk_dict: str = "/var/lib/mecab/dic/open-jtalk/naist-jdic"
    open_jtalk_voice: str = (
        "/usr/share/hts-voice/nitech-jp-atr503-m001/nitech_jp_atr503_m001.htsvoice"
    )
    # --- ログ ---
    log_file: str = "okaeri.log"
    log_max_bytes: int = 524288
    log_backup_count: int = 3


_POSITIVE_NUMBERS = ("poll_interval_sec", "away_threshold_sec", "log_max_bytes")
_PATH_KEYS = ("audio_file", "log_file")


def _check_types(cfg: Config) -> None:
    for f in fields(Config):
        value = getattr(cfg, f.name)
        # 型は、初期値の型で決める (phone_ip だけ初期値が無いので文字列)
        expected = str if f.default is MISSING else type(f.default)
        if expected is float:
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        elif expected is int:
            ok = isinstance(value, int) and not isinstance(value, bool)
        else:
            ok = isinstance(value, expected)
        if not ok:
            label = {str: "文字列", int: "整数", float: "数値"}[expected]
            raise ConfigError(f"{f.name} は{label}で書いてください (今の値: {value!r})")


def _validate(cfg: Config) -> None:
    _check_types(cfg)
    try:
        ip = ipaddress.ip_address(cfg.phone_ip)
    except ValueError:
        raise ConfigError(f"phone_ip が IP アドレスではありません: {cfg.phone_ip!r}") from None
    if ip.version != 4:
        raise ConfigError("phone_ip は IPv4 アドレスにしてください")
    if cfg.network_check_host:
        try:
            ipaddress.IPv4Address(cfg.network_check_host)
        except ValueError:
            raise ConfigError(
                f"network_check_host は IPv4 アドレスか空文字にしてください: {cfg.network_check_host!r}"
            ) from None
    for name in _POSITIVE_NUMBERS:
        if getattr(cfg, name) <= 0:
            raise ConfigError(f"{name} は 0 より大きい値にしてください")
    for name in ("arrive_confirm_count", "ping_attempts", "ping_timeout_sec"):
        if getattr(cfg, name) < 1:
            raise ConfigError(f"{name} は 1 以上にしてください")
    if cfg.startup_settle_sec < 0:
        raise ConfigError("startup_settle_sec は 0 以上にしてください")
    if cfg.log_backup_count < 0:
        raise ConfigError("log_backup_count は 0 以上にしてください")
    if not 0 <= cfg.volume_percent <= 100:
        raise ConfigError("volume_percent は 0〜100 にしてください")
    if not cfg.greeting_text.strip():
        raise ConfigError("greeting_text が空です")


def load_config(path: Path | str | None = None) -> Config:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(
            f"設定ファイルがありません: {path}\n"
            "config.example.toml を config.toml にコピーして、phone_ip を書き換えてください。"
        ) from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"設定ファイルの書き方が正しくありません ({path}): {e}") from None

    known = {f.name for f in fields(Config)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(f"未知の設定項目があります (書き間違いの可能性): {', '.join(unknown)}")
    if "phone_ip" not in raw:
        raise ConfigError("phone_ip が設定されていません")

    try:
        cfg = Config(**raw)
    except TypeError as e:
        raise ConfigError(f"設定の値が正しくありません: {e}") from None

    # 相対パスは設定ファイルのあるフォルダ基準にする (どこから起動しても同じ場所を指す)。
    # 初期値 (okaeri.mp3 等) も同じ扱いにするため、Config を作ったあとで解決する。
    base = path.resolve().parent
    resolved = {}
    for key in _PATH_KEYS:
        value = getattr(cfg, key)
        if value and not Path(value).is_absolute():
            resolved[key] = str(base / value)
    cfg = replace(cfg, **resolved)

    _validate(cfg)
    return cfg
