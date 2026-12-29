from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(value, minimum)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_path(name: str) -> Path | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    return Path(raw).expanduser().resolve()


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    download_ttl_seconds: int
    max_filesize_mb: int
    max_height: int
    download_timeout_seconds: int
    max_concurrent_downloads: int
    queue_timeout_seconds: int
    cleanup_interval_seconds: int
    rate_limit_requests: int
    rate_limit_window_seconds: int
    trust_proxy: bool
    cookies_file: Path | None


settings = Settings(
    data_dir=Path(os.getenv("DOWNLDR_DATA_DIR", str(BASE_DIR / "data"))).expanduser().resolve(),
    download_ttl_seconds=_env_int("DOWNLDR_DOWNLOAD_TTL_SECONDS", 900),
    max_filesize_mb=_env_int("DOWNLDR_MAX_FILESIZE_MB", 250),
    max_height=_env_int("DOWNLDR_MAX_HEIGHT", 720, minimum=144),
    download_timeout_seconds=_env_int("DOWNLDR_DOWNLOAD_TIMEOUT_SECONDS", 180),
    max_concurrent_downloads=_env_int("DOWNLDR_MAX_CONCURRENT_DOWNLOADS", 3),
    queue_timeout_seconds=_env_int("DOWNLDR_QUEUE_TIMEOUT_SECONDS", 15),
    cleanup_interval_seconds=_env_int("DOWNLDR_CLEANUP_INTERVAL_SECONDS", 60),
    rate_limit_requests=_env_int("DOWNLDR_RATE_LIMIT_REQUESTS", 10),
    rate_limit_window_seconds=_env_int("DOWNLDR_RATE_LIMIT_WINDOW_SECONDS", 300),
    trust_proxy=_env_bool("DOWNLDR_TRUST_PROXY", False),
    cookies_file=_env_path("DOWNLDR_COOKIES_FILE"),
)
