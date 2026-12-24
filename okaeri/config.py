"""設定ファイル (TOML) の読み込みと検証。

設定は config.toml 1つにまとめる。実設定 (IP 等) はリポジトリに入れず、
config.example.toml をコピーして使う。
"""

from __future__ import annotations

import ipaddress
import tomllib
from dataclasses import MISSING, dataclass, field, fields, replace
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
    poll_interval_sec: float = 5.0
    away_threshold_sec: float = 1800.0
    arrive_confirm_count: int = 2
    startup_settle_sec: float = 60.0
    ping_attempts: int = 3
    ping_timeout_sec: int = 2
    # iPhone からの通知で直した phone_ip の保存先 (空なら保存せず、再起動で config の値に戻る)
    phone_ip_state_file: str = ""  # 設定ファイル経由なら、下の load_config が初期値を補う
    # 在宅/不在の状態の保存先 (再起動をまたいで引き継ぐ。空なら保存せず、起動のたびに観測で決め直す)
    home_state_file: str = ""  # 同上
    # IP が変わっても MAC で探し直す (v1.6)。ping がこの秒数届かなくなったら探し始め、
    # 見つかるまで rediscovery_interval_sec ごとに繰り返す。AWAY の間は、サブネット走査だけ
    # rediscovery_away_sweep_interval_sec ごとに間引く (mDNS の問い合わせは毎回)
    rediscovery_enabled: bool = True
    rediscovery_after_sec: float = 120.0
    rediscovery_interval_sec: float = 180.0
    rediscovery_away_sweep_interval_sec: float = 900.0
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
    # --- 発声の直列化 (帰宅の挨拶と朝ブリーフが重ならないようにする) ---
    speech_gap_sec: float = 1.0
    speech_lock_file: str = ""  # 設定ファイル経由なら、下の load_config が初期値を補う
    # --- 朝ブリーフ (v1.1) ---
    brief_enabled: bool = False
    # repr=False: 万一 Config を表示・ログしても、トークンが出ないようにする
    brief_token: str = field(default="", repr=False)
    brief_port: int = 8787
    brief_dir: str = "brief"
    brief_volume_percent: int = 70
    brief_volume_start_percent: int = 30
    brief_volume_ramp_sec: float = 8.0
    brief_max_bytes: int = 10485760
    brief_max_play_sec: float = 300.0
    brief_require_ntp_sync: bool = True
    # --- iPhone からの帰宅通知 (ping が iPhone を見失っても帰宅を拾う) ---
    # 空なら使わない。受け口は朝ブリーフと同じ (brief_port・tailscale serve)。
    arrive_token: str = field(default="", repr=False)
    # --- 音楽の自動再生 (v1.4) / 音楽管理 API (v1.5) ---
    music_enabled: bool = False
    # m3u プレイリストのパス。~ はホームに展開する。曲ファイル自体はリポジトリに入れない
    # 初期の既定アルバムとして扱い、スペースで変えた既定は状態ファイルに残る
    music_playlist: str = ""
    # アルバム置き場。各サブフォルダの playlist.m3u が1アルバムになる
    music_library_dir: str = "~/music"
    # 帰宅時の自動再生。スペースで切り替えた値は状態ファイルに残る
    music_autoplay_enabled: bool = True
    # 左右チャンネルを混ぜてモノラル再生するか。スペースで切り替えた値は状態ファイルに残る
    music_mono_enabled: bool = False
    music_volume_percent: int = 80
    music_fade_sec: float = 3.0
    # 挨拶のあと、音楽を始めるまでの間隔 (秒)
    music_start_delay_sec: float = 2.0
    # ブラウザ (Muse スペース) から音楽 API を呼べる Origin。カンマ区切り。
    # https://*.example.com の形でサブドメイン全体も書ける
    music_allowed_origins: str = "https://muse.ai,https://*.muse.ai"
    music_state_file: str = ""    # 設定ファイル経由なら、下の load_config が初期値を補う
    music_control_file: str = ""  # 同上。CLI (`--music ...`) とのやり取り用
    music_status_file: str = ""   # 同上
    music_auth_file: str = ""     # 同上。スペース用ペアリングトークンのハッシュ保存先
    # --- ログ ---
    log_file: str = "okaeri.log"
    log_max_bytes: int = 524288
    log_backup_count: int = 3


_POSITIVE_NUMBERS = (
    "poll_interval_sec", "away_threshold_sec", "log_max_bytes", "brief_max_bytes", "brief_max_play_sec",
)
_PATH_KEYS = ("audio_file", "log_file", "brief_dir", "speech_lock_file", "phone_ip_state_file", "home_state_file",
              "music_library_dir", "music_state_file", "music_control_file", "music_status_file",
              "music_auth_file")
_SECRET_KEYS = ("brief_token", "arrive_token")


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
            label = {str: "文字列", int: "整数", float: "数値", bool: "true か false"}[expected]
            shown = "(非表示)" if f.name in _SECRET_KEYS else repr(value)
            raise ConfigError(f"{f.name} は{label}で書いてください (今の値: {shown})")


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
    if cfg.rediscovery_after_sec < 0:
        raise ConfigError("rediscovery_after_sec は 0 以上にしてください")
    for name in ("rediscovery_interval_sec", "rediscovery_away_sweep_interval_sec"):
        if getattr(cfg, name) <= 0:
            raise ConfigError(f"{name} は 0 より大きい値にしてください")
    if cfg.log_backup_count < 0:
        raise ConfigError("log_backup_count は 0 以上にしてください")
    if not 0 <= cfg.volume_percent <= 100:
        raise ConfigError("volume_percent は 0〜100 にしてください")
    if not cfg.greeting_text.strip():
        raise ConfigError("greeting_text が空です")
    _validate_brief(cfg)
    _validate_arrive(cfg)
    _validate_music(cfg)


def _validate_brief(cfg: Config) -> None:
    if cfg.speech_gap_sec < 0:
        raise ConfigError("speech_gap_sec は 0 以上にしてください")
    if not 1024 <= cfg.brief_port <= 65535:
        raise ConfigError("brief_port は 1024〜65535 にしてください")
    for name in ("brief_volume_percent", "brief_volume_start_percent"):
        if not 0 <= getattr(cfg, name) <= 100:
            raise ConfigError(f"{name} は 0〜100 にしてください")
    if cfg.brief_volume_start_percent > cfg.brief_volume_percent:
        raise ConfigError("brief_volume_start_percent は brief_volume_percent 以下にしてください (小さく始めて上げる)")
    if cfg.brief_volume_ramp_sec < 0:
        raise ConfigError("brief_volume_ramp_sec は 0 以上にしてください")
    if not cfg.brief_dir.strip():
        raise ConfigError("brief_dir が空です")
    if cfg.brief_enabled:
        token = cfg.brief_token
        if not token:
            raise ConfigError(
                "brief_enabled = true には brief_token が必要です。"
                "`python3 -m okaeri --gen-token` で作って、config.toml に書いてください"
            )
        # 値そのものは、メッセージに出さない
        if len(token) < 32 or not token.isascii() or not token.isprintable() or token != token.strip() or " " in token:
            raise ConfigError(
                "brief_token は、空白を含まない英数字記号の32文字以上にしてください "
                "(`python3 -m okaeri --gen-token` で作れます)"
            )


def _token_problem(token: str) -> bool:
    # 値そのものは、メッセージに出さない
    return len(token) < 32 or not token.isascii() or not token.isprintable() or token != token.strip() or " " in token


def _validate_arrive(cfg: Config) -> None:
    if not cfg.arrive_token:
        return
    if _token_problem(cfg.arrive_token):
        raise ConfigError(
            "arrive_token は、空白を含まない英数字記号の32文字以上にしてください "
            "(`python3 -m okaeri --gen-token` で作れます)"
        )
    if cfg.arrive_token == cfg.brief_token:
        raise ConfigError("arrive_token は brief_token と別の値にしてください (Muse と iPhone で使い回さない)")


def _validate_music(cfg: Config) -> None:
    if not 0 <= cfg.music_volume_percent <= 100:
        raise ConfigError("music_volume_percent は 0〜100 にしてください")
    if cfg.music_fade_sec < 0:
        raise ConfigError("music_fade_sec は 0 以上にしてください")
    if cfg.music_start_delay_sec < 0:
        raise ConfigError("music_start_delay_sec は 0 以上にしてください")
    if cfg.music_enabled and not cfg.music_playlist.strip():
        raise ConfigError("music_enabled = true には music_playlist (m3u のパス) が必要です")
    if cfg.music_enabled and not cfg.music_library_dir.strip():
        raise ConfigError("music_enabled = true には music_library_dir が必要です")
    for origin in (part.strip() for part in cfg.music_allowed_origins.split(",")):
        if not origin:
            continue
        if not (origin.startswith("https://") or origin.startswith("hatch-spaces://")
                or origin.startswith("http://localhost")
                or origin.startswith("http://127.0.0.1")) or "/" in origin.split("://", 1)[1]:
            raise ConfigError(
                "music_allowed_origins は https://example.com の形で書いてください "
                f"(今の値: {origin!r})"
            )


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

    # 発声のロックファイルは、設定ファイルを経由するときだけ初期値で有効にする
    # (既存の config.toml に項目が無くても、別プロセスの `--test-sound` と直列化される)。
    # Config を直接作るテスト等では、ファイルを作らない。
    raw.setdefault("speech_lock_file", "okaeri.speech.lock")
    raw.setdefault("phone_ip_state_file", "phone_ip.state")
    raw.setdefault("home_state_file", "okaeri.state")
    raw.setdefault("music_state_file", "music.state.json")
    raw.setdefault("music_control_file", "music.control.json")
    raw.setdefault("music_status_file", "music.status.json")
    raw.setdefault("music_auth_file", "music.auth.json")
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
        if value and not value.startswith("~") and not Path(value).is_absolute():
            resolved[key] = str(base / value)
    cfg = replace(cfg, **resolved)

    _validate(cfg)
    return cfg
