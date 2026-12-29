from __future__ import annotations

import os
import tempfile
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


def _env_str(name: str) -> str | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    value = raw.strip()
    return value or None


def _is_vercel() -> bool:
    return os.getenv("VERCEL") == "1" or bool(os.getenv("VERCEL_ENV"))


def _resolve_storage_backend(*, is_vercel: bool) -> str:
    raw = (os.getenv("DOWNLDR_STORAGE_BACKEND") or "auto").strip().lower()
    if raw in {"local", "blob"}:
        return raw
    if is_vercel:
        return "blob"
    if any(
        os.getenv(name)
        for name in (
            "BLOB_READ_WRITE_TOKEN",
            "VERCEL_BLOB_READ_WRITE_TOKEN",
            "BLOB_STORE_ID",
        )
    ):
        return "blob"
    return "local"


def _resolve_data_dir(*, is_vercel: bool) -> Path:
    raw = os.getenv("DOWNLDR_DATA_DIR")
    if raw is not None and raw.strip():
        return Path(raw).expanduser().resolve()
    if is_vercel:
        return Path(tempfile.gettempdir()) / "downldr"
    return (BASE_DIR / "data").resolve()


def _resolve_blob_access() -> str:
    raw = (os.getenv("DOWNLDR_BLOB_ACCESS") or "private").strip().lower()
    return raw if raw in {"private", "public"} else "private"


def _resolve_site_url() -> str | None:
    for name in ("DOWNLDR_SITE_URL", "VERCEL_PROJECT_PRODUCTION_URL"):
        raw = os.getenv(name)
        if raw is not None and raw.strip():
            return raw.strip()
    return None


_IS_VERCEL = _is_vercel()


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
    is_vercel: bool
    storage_backend: str
    blob_access: str
    signing_secret: str | None
    cron_secret: str | None
    site_url: str | None


settings = Settings(
    data_dir=_resolve_data_dir(is_vercel=_IS_VERCEL),
    download_ttl_seconds=_env_int("DOWNLDR_DOWNLOAD_TTL_SECONDS", 900),
    max_filesize_mb=_env_int("DOWNLDR_MAX_FILESIZE_MB", 250),
    max_height=_env_int("DOWNLDR_MAX_HEIGHT", 1080, minimum=144),
    download_timeout_seconds=_env_int("DOWNLDR_DOWNLOAD_TIMEOUT_SECONDS", 180),
    max_concurrent_downloads=_env_int("DOWNLDR_MAX_CONCURRENT_DOWNLOADS", 3),
    queue_timeout_seconds=_env_int("DOWNLDR_QUEUE_TIMEOUT_SECONDS", 15),
    cleanup_interval_seconds=_env_int("DOWNLDR_CLEANUP_INTERVAL_SECONDS", 60),
    rate_limit_requests=_env_int("DOWNLDR_RATE_LIMIT_REQUESTS", 10),
    rate_limit_window_seconds=_env_int("DOWNLDR_RATE_LIMIT_WINDOW_SECONDS", 300),
    trust_proxy=_env_bool("DOWNLDR_TRUST_PROXY", False),
    cookies_file=_env_path("DOWNLDR_COOKIES_FILE"),
    is_vercel=_IS_VERCEL,
    storage_backend=_resolve_storage_backend(is_vercel=_IS_VERCEL),
    blob_access=_resolve_blob_access(),
    signing_secret=_env_str("DOWNLDR_SIGNING_SECRET"),
    cron_secret=_env_str("CRON_SECRET"),
    site_url=_resolve_site_url(),
)
