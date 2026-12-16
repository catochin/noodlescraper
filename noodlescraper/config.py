"""Application configuration loaded from optional NOODLESCRAPER_* environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

_DEFAULT_CACHE_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True, slots=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 6969
    reload: bool = False
    cache_dir: Path = _DEFAULT_CACHE_DIR
    mirror_cache_ttl: int = 600
    http_timeout: int = 15
    stream_timeout: int = 30
    porno365_verify_ssl: bool = False
    disable_bg_refresh: bool = False


def _env_str(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip()


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return value if value >= minimum else default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return default


def _env_path(name: str, default: Path) -> Path:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return Path(raw.strip()).expanduser().resolve()


def load_settings() -> Settings:
    """Build immutable Settings from optional NOODLESCRAPER_* environment variables."""
    return Settings(
        host=_env_str("NOODLESCRAPER_HOST", "127.0.0.1"),
        port=_env_int("NOODLESCRAPER_PORT", 6969, minimum=1),
        reload=_env_bool("NOODLESCRAPER_RELOAD", False),
        cache_dir=_env_path("NOODLESCRAPER_CACHE_DIR", _DEFAULT_CACHE_DIR),
        mirror_cache_ttl=_env_int("NOODLESCRAPER_MIRROR_CACHE_TTL", 600, minimum=10),
        http_timeout=_env_int("NOODLESCRAPER_HTTP_TIMEOUT", 15, minimum=1),
        stream_timeout=_env_int("NOODLESCRAPER_STREAM_TIMEOUT", 30, minimum=1),
        porno365_verify_ssl=_env_bool("NOODLESCRAPER_PORNO365_VERIFY_SSL", False),
        disable_bg_refresh=_env_bool("NOODLESCRAPER_DISABLE_BG_REFRESH", False),
    )
