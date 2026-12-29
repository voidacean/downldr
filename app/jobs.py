"""Persistent download job records for the polling API.

Jobs are stored in memory locally and as small private Vercel Blobs when
running on Vercel, so a job created by one serverless instance can be polled
or cancelled from another instance.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from dataclasses import asdict, dataclass, replace
from typing import Any
from urllib.parse import quote

from .blob_storage import (
    StorageError,
    StorageNotConfiguredError,
)
from .config import settings

logger = logging.getLogger("downldr.jobs")

JOB_QUEUED = "queued"
JOB_FETCHING = "fetching"
JOB_FINISHING = "finishing"
JOB_READY = "ready"
JOB_ERROR = "error"
JOB_CANCELLED = "cancelled"

TERMINAL_STATUSES = frozenset({JOB_READY, JOB_ERROR, JOB_CANCELLED})
CANCELLABLE_STATUSES = frozenset({JOB_QUEUED, JOB_FETCHING})

JOB_PREFIX = "downldr-jobs/"
_JOB_ID_RE = re.compile(r"^\d{10,}-[A-Za-z0-9_-]{16,64}$")
_JOB_BLOB_RE = re.compile(r"^downldr-jobs/(\d+)-[A-Za-z0-9_-]+\.(?:json|cancel)$")


def new_job_id() -> str:
    return f"{int(time.time())}-{secrets.token_urlsafe(24)}"


def is_valid_job_id(value: str) -> bool:
    return isinstance(value, str) and bool(_JOB_ID_RE.fullmatch(value))


def job_retention_seconds() -> float:
    return float(
        settings.download_ttl_seconds + settings.download_timeout_seconds + 600
    )


def job_max_runtime_seconds() -> float:
    """How long a non-terminal job may live before it is treated as stale."""
    return float(
        settings.queue_timeout_seconds + settings.download_timeout_seconds + 90
    )


def _is_expired(record: "JobRecord", now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return now > record.created_at + job_retention_seconds()


def _preserve_cancel_state(current: "JobRecord", changes: dict[str, Any]) -> None:
    """Keep cancellation sticky while a job is still non-terminal."""
    if (
        current.cancel_requested
        and current.status not in TERMINAL_STATUSES
        and changes.get("status") not in TERMINAL_STATUSES
    ):
        changes["cancel_requested"] = True
        if current.message == "Cancelling…" and "message" in changes:
            changes["message"] = "Cancelling…"


@dataclass(frozen=True)
class JobRecord:
    id: str
    quality: str
    status: str
    message: str
    created_at: float
    updated_at: float
    preview: dict[str, Any] | None = None
    progress: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    cancel_requested: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> "JobRecord":
        if not isinstance(data, dict):
            raise ValueError("Job record is not an object.")
        job_id = data.get("id")
        quality = data.get("quality")
        status = data.get("status")
        message = data.get("message")
        created_at = data.get("created_at")
        updated_at = data.get("updated_at")
        if (
            not isinstance(job_id, str)
            or not is_valid_job_id(job_id)
            or not isinstance(quality, str)
            or not isinstance(status, str)
            or not isinstance(message, str)
            or isinstance(created_at, bool)
            or not isinstance(created_at, (int, float))
            or isinstance(updated_at, bool)
            or not isinstance(updated_at, (int, float))
        ):
            raise ValueError("Job record is missing required fields.")
        for field in ("preview", "progress", "result", "error"):
            value = data.get(field)
            if value is not None and not isinstance(value, dict):
                raise ValueError(f"Job record field {field} is invalid.")
        return cls(
            id=job_id,
            quality=quality,
            status=status,
            message=message,
            created_at=float(created_at),
            updated_at=float(updated_at),
            preview=data.get("preview"),
            progress=data.get("progress"),
            result=data.get("result"),
            error=data.get("error"),
            cancel_requested=bool(data.get("cancel_requested", False)),
        )


def public_job(record: JobRecord) -> dict[str, Any]:
    return {
        "job_id": record.id,
        "status": record.status,
        "message": record.message,
        "quality": record.quality,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "preview": record.preview,
        "progress": record.progress,
        "result": record.result,
        "error": record.error,
        "cancel_requested": record.cancel_requested,
        "can_cancel": (
            record.status in CANCELLABLE_STATUSES and not record.cancel_requested
        ),
    }


class LocalJobStore:
    """In-memory job store used by the local disk backend."""

    def __init__(self) -> None:
        self._jobs: dict[str, JobRecord] = {}
        self._lock = threading.Lock()

    async def create(self, record: JobRecord) -> JobRecord:
        with self._lock:
            self._jobs[record.id] = record
        return record

    async def get(self, job_id: str) -> JobRecord | None:
        with self._lock:
            record = self._jobs.get(job_id)
            if record is not None and _is_expired(record):
                self._jobs.pop(job_id, None)
                return None
            return record

    async def update(self, job_id: str, **changes: Any) -> JobRecord | None:
        with self._lock:
            current = self._jobs.get(job_id)
            if current is None:
                return None
            if current.status in TERMINAL_STATUSES:
                return current
            _preserve_cancel_state(current, changes)
            if "updated_at" not in changes:
                changes["updated_at"] = time.time()
            updated = replace(current, **changes)
            self._jobs[job_id] = updated
            return updated

    async def request_cancel(self, job_id: str) -> JobRecord | None:
        with self._lock:
            current = self._jobs.get(job_id)
            if current is None:
                return None
            if current.status not in CANCELLABLE_STATUSES:
                return current
            updated = replace(
                current,
                cancel_requested=True,
                message="Cancelling…",
                updated_at=time.time(),
            )
            self._jobs[job_id] = updated
            return updated

    async def is_cancel_requested(self, job_id: str) -> bool:
        with self._lock:
            record = self._jobs.get(job_id)
            return bool(
                record is not None
                and (record.cancel_requested or record.status == JOB_CANCELLED)
            )

    async def cleanup(self, now: float | None = None) -> int:
        current_time = time.time() if now is None else now
        with self._lock:
            expired = [
                job_id
                for job_id, record in self._jobs.items()
                if _is_expired(record, current_time)
            ]
            for job_id in expired:
                self._jobs.pop(job_id, None)
        if expired:
            logger.info("Removed %s expired download job(s)", len(expired))
        return len(expired)


class BlobJobStore:
    """Job store backed by small private Vercel Blob JSON documents."""

    def _blob_module(self) -> Any:
        try:
            from vercel import blob
        except ImportError as exc:
            raise StorageNotConfiguredError(
                "Download storage isn't available on this server."
            ) from exc
        return blob

    @staticmethod
    def _json_pathname(job_id: str) -> str:
        return f"{JOB_PREFIX}{job_id}.json"

    @staticmethod
    def _cancel_pathname(job_id: str) -> str:
        return f"{JOB_PREFIX}{job_id}.cancel"

    async def _write_json(self, record: JobRecord) -> None:
        blob = self._blob_module()
        body = json.dumps(
            record.to_dict(), separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        try:
            await blob.put_blob(
                self._json_pathname(record.id),
                body,
                access=settings.blob_access,
                content_length=len(body),
                content_type="application/json",
                allow_overwrite=True,
                cache_control_max_age=60,
            )
        except blob.BlobCredentialsError as exc:
            logger.error("Vercel Blob credentials are missing or invalid: %s", exc)
            raise StorageNotConfiguredError(
                "Download storage isn't configured on this server."
            ) from exc
        except blob.BlobError as exc:
            logger.error("Vercel Blob job write failed: %s", exc)
            raise StorageError(
                "Couldn't update download status right now. Try again in a moment."
            ) from exc
        except Exception as exc:
            logger.exception("Unexpected error while writing a download job blob")
            raise StorageError(
                "Couldn't update download status right now. Try again in a moment."
            ) from exc

    async def _read_json(self, job_id: str) -> Any | None:
        blob = self._blob_module()
        pathname = self._json_pathname(job_id)
        try:
            # Job blobs are overwritten on every update. Ask the metadata API
            # (which is not CDN-cached) for the latest etag/URL, then use that
            # etag as a cache-busting query parameter on the delivery URL so a
            # poll never receives a stale cached snapshot.
            meta = await blob.head_blob(pathname)
            target = pathname
            url = getattr(meta, "url", None)
            if isinstance(url, str) and url:
                etag = getattr(meta, "etag", None) or time.time_ns()
                separator = "&" if "?" in url else "?"
                target = f"{url}{separator}v={quote(str(etag), safe='')}"
            result = await blob.get_blob(target, access=settings.blob_access)
        except blob.BlobNotFoundError:
            return None
        except blob.BlobCredentialsError as exc:
            logger.error("Vercel Blob credentials are missing or invalid: %s", exc)
            raise StorageNotConfiguredError(
                "Download storage isn't configured on this server."
            ) from exc
        except blob.BlobError as exc:
            logger.error("Vercel Blob job read failed: %s", exc)
            raise StorageError(
                "Couldn't check download status right now. Try again in a moment."
            ) from exc
        except Exception as exc:
            logger.exception("Unexpected error while reading a download job blob")
            raise StorageError(
                "Couldn't check download status right now. Try again in a moment."
            ) from exc
        try:
            return json.loads(result.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Ignoring malformed download job blob %s", job_id)
            return None

    async def create(self, record: JobRecord) -> JobRecord:
        await self._write_json(record)
        return record

    async def get(self, job_id: str) -> JobRecord | None:
        data = await self._read_json(job_id)
        if data is None:
            return None
        try:
            record = JobRecord.from_dict(data)
        except ValueError:
            logger.warning("Ignoring invalid download job record %s", job_id)
            return None
        if _is_expired(record):
            return None
        return record

    async def update(self, job_id: str, **changes: Any) -> JobRecord | None:
        current = await self.get(job_id)
        if current is None:
            return None
        if current.status in TERMINAL_STATUSES:
            return current
        _preserve_cancel_state(current, changes)
        if "updated_at" not in changes:
            changes["updated_at"] = time.time()
        updated = replace(current, **changes)
        await self._write_json(updated)
        return updated

    async def request_cancel(self, job_id: str) -> JobRecord | None:
        current = await self.get(job_id)
        if current is None:
            return None
        if current.status not in CANCELLABLE_STATUSES or current.cancel_requested:
            return current
        blob = self._blob_module()
        try:
            await blob.put_blob(
                self._cancel_pathname(job_id),
                b"1",
                access=settings.blob_access,
                content_length=1,
                content_type="text/plain",
                allow_overwrite=True,
                cache_control_max_age=60,
            )
        except blob.BlobCredentialsError as exc:
            logger.error("Vercel Blob credentials are missing or invalid: %s", exc)
            raise StorageNotConfiguredError(
                "Download storage isn't configured on this server."
            ) from exc
        except blob.BlobError as exc:
            logger.error("Vercel Blob cancel marker write failed: %s", exc)
            raise StorageError(
                "Couldn't cancel that download right now. Try again in a moment."
            ) from exc
        except Exception as exc:
            logger.exception("Unexpected error while writing a cancel marker blob")
            raise StorageError(
                "Couldn't cancel that download right now. Try again in a moment."
            ) from exc
        return replace(
            current,
            cancel_requested=True,
            message="Cancelling…",
            updated_at=time.time(),
        )

    async def is_cancel_requested(self, job_id: str) -> bool:
        blob = self._blob_module()
        try:
            await blob.head_blob(self._cancel_pathname(job_id))
            return True
        except blob.BlobNotFoundError:
            return False
        except blob.BlobCredentialsError as exc:
            logger.error("Vercel Blob credentials are missing or invalid: %s", exc)
            raise StorageNotConfiguredError(
                "Download storage isn't configured on this server."
            ) from exc
        except blob.BlobError as exc:
            logger.warning("Vercel Blob cancel check failed: %s", exc)
            raise StorageError(
                "Couldn't check cancellation status right now."
            ) from exc

    async def cleanup(self, now: float | None = None) -> int:
        blob = self._blob_module()
        current_time = time.time() if now is None else now
        retention = job_retention_seconds()
        expired: list[str] = []
        expired_jobs: set[str] = set()
        try:
            async for item in blob.query_blobs(prefix=JOB_PREFIX):
                pathname = getattr(item, "pathname", "")
                match = _JOB_BLOB_RE.match(pathname)
                if not match:
                    continue
                created_at = int(match.group(1))
                if created_at + retention <= current_time:
                    expired.append(pathname)
                    expired_jobs.add(pathname.rsplit(".", 1)[0])
            for start in range(0, len(expired), 1000):
                await blob.delete_blob(expired[start : start + 1000])
        except blob.BlobCredentialsError as exc:
            logger.error("Vercel Blob credentials are missing or invalid: %s", exc)
            raise StorageNotConfiguredError(
                "Download storage isn't configured on this server."
            ) from exc
        except blob.BlobError as exc:
            logger.error("Vercel Blob job cleanup failed: %s", exc)
            raise StorageError("Couldn't clean up expired jobs right now.") from exc
        except Exception as exc:
            logger.exception("Unexpected error while cleaning up download jobs")
            raise StorageError("Couldn't clean up expired jobs right now.") from exc

        count = len(expired_jobs)
        if count:
            logger.info("Removed %s expired download job record(s)", count)
        return count


def create_job_store(backend: str) -> LocalJobStore | BlobJobStore:
    if backend == "blob":
        return BlobJobStore()
    return LocalJobStore()
