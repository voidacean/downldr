"""In-memory registry of temporary downloads backed by per-job directories."""

from __future__ import annotations

import logging
import secrets
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .config import settings

logger = logging.getLogger("downldr.store")


@dataclass(frozen=True)
class DownloadRecord:
    token: str
    path: Path
    job_dir: Path
    filename: str
    media_type: str
    size_bytes: int
    created_at: float
    expires_at: float


class DownloadStore:
    def __init__(self, root: Path) -> None:
        self._root = root
        self._root.mkdir(parents=True, exist_ok=True)
        self._records: dict[str, DownloadRecord] = {}
        self._lock = threading.Lock()

    @property
    def root(self) -> Path:
        return self._root

    def register(self, *, path: Path, job_dir: Path, filename: str, media_type: str, size_bytes: int) -> DownloadRecord:
        now = time.time()
        record = DownloadRecord(
            token=secrets.token_urlsafe(32),
            path=path,
            job_dir=job_dir,
            filename=filename,
            media_type=media_type,
            size_bytes=size_bytes,
            created_at=now,
            expires_at=now + settings.download_ttl_seconds,
        )
        with self._lock:
            self._records[record.token] = record
        return record

    def get(self, token: str) -> DownloadRecord | None:
        expired: DownloadRecord | None = None
        with self._lock:
            record = self._records.get(token)
            if record is not None and record.expires_at <= time.time():
                self._records.pop(token, None)
                expired = record
                record = None

        if expired is not None:
            self._remove_job_dir(expired.job_dir)

        if record is not None and not record.path.exists():
            with self._lock:
                self._records.pop(token, None)
            return None
        return record

    def cleanup_expired(self) -> int:
        now = time.time()
        with self._lock:
            expired = [record for record in self._records.values() if record.expires_at <= now]
            for record in expired:
                self._records.pop(record.token, None)
        for record in expired:
            self._remove_job_dir(record.job_dir)
        if expired:
            logger.info("Removed %s expired download(s)", len(expired))
        return len(expired)

    def cleanup_orphans(self) -> int:
        """Remove job directories left behind by previous runs.

        Only directories older than twice the download TTL are touched, so
        this is safe even if a download from another process is still recent.
        """
        cutoff = time.time() - (settings.download_ttl_seconds * 2)
        with self._lock:
            known = {record.job_dir.resolve() for record in self._records.values()}

        removed = 0
        for child in self._root.iterdir():
            try:
                resolved = child.resolve()
                if resolved in known or child.stat().st_mtime > cutoff:
                    continue
            except OSError:
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
            removed += 1
        if removed:
            logger.info("Removed %s orphaned download directory(ies)", removed)
        return removed

    def cleanup_all(self) -> None:
        with self._lock:
            records = list(self._records.values())
            self._records.clear()
        for record in records:
            self._remove_job_dir(record.job_dir)

    @staticmethod
    def _remove_job_dir(job_dir: Path) -> None:
        try:
            shutil.rmtree(job_dir, ignore_errors=True)
        except OSError:
            logger.exception("Failed to remove download directory %s", job_dir)
