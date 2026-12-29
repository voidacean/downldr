"""Background execution of download jobs."""

from __future__ import annotations

import asyncio
import logging
import shutil
import threading
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .blob_storage import (
    StorageError,
    delete_download as delete_blob_download,
    pathname_for_download,
    upload_download as upload_blob_download,
)
from .config import settings
from .downloader import (
    DownloadCancelled,
    DownloadError,
    DownloadProgress,
    PreparedDownload,
    download_video,
    fetch_video_info,
)
from .jobs import (
    JOB_CANCELLED,
    JOB_ERROR,
    JOB_FETCHING,
    JOB_FINISHING,
    JOB_QUEUED,
    JOB_READY,
    BlobJobStore,
    JobRecord,
    LocalJobStore,
    new_job_id,
)
from .qualities import Quality
from .store import DownloadStore
from .tokens import DownloadToken, sign_token

logger = logging.getLogger("downldr.runner")

JobStore = LocalJobStore | BlobJobStore

_background_tasks: set[asyncio.Task[Any]] = set()
_METADATA_TIMEOUT_SECONDS = 25.0


def _background_task_done(task: asyncio.Task[Any]) -> None:
    _background_tasks.discard(task)
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error(
            "Background download job failed",
            exc_info=(type(error), error, error.__traceback__),
        )


def schedule_background(coro: Any) -> bool:
    """Keep a job coroutine alive after the HTTP response on Vercel or locally."""
    try:
        from vercel.cache.context import get_context
    except Exception:
        wait_until = None
    else:
        wait_until = get_context().wait_until

    if callable(wait_until):
        try:
            wait_until(coro)
            return True
        except Exception:
            logger.exception("Could not register background work with wait_until")
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            return False

    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_task_done)
    return True


def new_job_record(*, quality: str) -> JobRecord:
    now = time.time()
    return JobRecord(
        id=new_job_id(),
        quality=quality,
        status=JOB_QUEUED,
        message="Queued…",
        created_at=now,
        updated_at=now,
    )


@dataclass(frozen=True)
class _LiveSnapshot:
    version: int
    status: str
    message: str
    progress: dict[str, Any] | None
    cancel_requested: bool


class _LiveProgress:
    """Thread-safe snapshot of the running job's stage and download progress."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._version = 0
        self._status = JOB_FETCHING
        self._message = "Fetching video…"
        self._progress: dict[str, Any] | None = None
        self._finishing = False
        self._cancel_requested = False
        self._max_percent: float | None = None

    def update(self, progress: DownloadProgress) -> None:
        with self._lock:
            if progress.stage == "finishing":
                self._finishing = True
            if self._finishing:
                self._status = JOB_FINISHING
                self._message = "Finishing up…"
            else:
                self._status = JOB_FETCHING
                self._message = "Fetching video…"

            data: dict[str, Any] = {}
            if progress.percent is not None:
                if self._max_percent is None:
                    self._max_percent = progress.percent
                else:
                    self._max_percent = max(self._max_percent, progress.percent)
                data["percent"] = round(self._max_percent, 1)
            if progress.downloaded_bytes is not None:
                data["downloaded_bytes"] = progress.downloaded_bytes
            if progress.total_bytes is not None:
                data["total_bytes"] = progress.total_bytes
            if progress.speed_bps is not None:
                data["speed_bps"] = int(progress.speed_bps)
            if progress.eta_seconds is not None:
                data["eta_seconds"] = progress.eta_seconds
            self._progress = data or None
            self._version += 1

    def set_finishing(self) -> None:
        with self._lock:
            self._finishing = True
            self._status = JOB_FINISHING
            self._message = "Finishing up…"
            self._progress = None
            self._version += 1

    def mark_cancel(self) -> None:
        with self._lock:
            self._cancel_requested = True
            self._message = "Cancelling…"
            self._version += 1

    def snapshot(self) -> _LiveSnapshot:
        with self._lock:
            return _LiveSnapshot(
                version=self._version,
                status=self._status,
                message=self._message,
                progress=self._progress,
                cancel_requested=self._cancel_requested,
            )


async def _cancel_requested_safe(job_store: JobStore, job_id: str) -> bool:
    try:
        return await job_store.is_cancel_requested(job_id)
    except Exception:
        logger.warning("Could not check cancellation for job %s", job_id, exc_info=True)
        return False


async def _update_safe(job_store: JobStore, job_id: str, **changes: Any) -> None:
    try:
        await job_store.update(job_id, **changes)
    except Exception:
        logger.warning("Could not update job %s", job_id, exc_info=True)


async def _write_terminal(
    job_store: JobStore,
    job_id: str,
    *,
    status: str,
    message: str,
    result: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
    cancel_requested: bool = False,
) -> None:
    await _update_safe(
        job_store,
        job_id,
        status=status,
        message=message,
        result=result,
        error=error,
        progress=None,
        cancel_requested=cancel_requested,
        updated_at=time.time(),
    )


async def run_download_job(
    *,
    job_id: str,
    url: str,
    quality: Quality,
    job_store: JobStore,
    downloads_root: Path,
    download_slots: asyncio.Semaphore,
    local_store: DownloadStore,
    use_blob: bool,
    signing_key: bytes | None,
) -> None:
    """Run one download job and keep its JobRecord up to date."""
    slot_acquired = False
    prepared: PreparedDownload | None = None
    uploaded_pathname: str | None = None
    watcher_task: asyncio.Task[None] | None = None
    stop_watcher = asyncio.Event()
    update_lock = asyncio.Lock()
    cancel_event = threading.Event()
    live = _LiveProgress()

    async def update_job(**changes: Any) -> None:
        async with update_lock:
            await job_store.update(job_id, **changes)

    async def cleanup_prepared() -> None:
        nonlocal prepared, uploaded_pathname
        try:
            if uploaded_pathname is not None:
                pathname = uploaded_pathname
                uploaded_pathname = None
                await delete_blob_download(pathname)
        finally:
            if prepared is not None:
                job_dir = prepared.job_dir
                prepared = None
                await asyncio.to_thread(
                    shutil.rmtree, job_dir, ignore_errors=True
                )

    async def stop_progress_watcher() -> None:
        nonlocal watcher_task
        stop_watcher.set()
        task = watcher_task
        watcher_task = None
        if task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
        except asyncio.TimeoutError:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        except asyncio.CancelledError:
            if task.cancelled():
                return
            task.cancel()
            raise
        except Exception:
            logger.warning("Progress watcher failed for job %s", job_id, exc_info=True)

    async def watcher() -> None:
        last_version = -1
        last_write = 0.0
        last_status: str | None = None
        while not stop_watcher.is_set():
            try:
                await asyncio.wait_for(stop_watcher.wait(), timeout=0.75)
                break
            except asyncio.TimeoutError:
                pass

            if await _cancel_requested_safe(job_store, job_id):
                cancel_event.set()
                live.mark_cancel()

            snapshot = live.snapshot()
            now = time.monotonic()
            status_changed = snapshot.status != last_status
            cancelling = snapshot.cancel_requested and snapshot.message == "Cancelling…"
            if snapshot.version != last_version and (
                now - last_write >= 1.0 or status_changed or cancelling
            ):
                try:
                    async with update_lock:
                        await job_store.update(
                            job_id,
                            status=snapshot.status,
                            message=snapshot.message,
                            progress=snapshot.progress,
                            cancel_requested=snapshot.cancel_requested,
                            updated_at=time.time(),
                        )
                except Exception:
                    logger.warning(
                        "Could not persist progress for job %s", job_id, exc_info=True
                    )
                last_version = snapshot.version
                last_write = now
                last_status = snapshot.status

    try:
        # Wait for a concurrency slot, respecting cancellation and the queue timeout.
        queue_deadline = time.monotonic() + settings.queue_timeout_seconds
        while True:
            remaining = queue_deadline - time.monotonic()
            if remaining <= 0:
                message = "The server is busy right now. Try again in a moment."
                await _write_terminal(
                    job_store,
                    job_id,
                    status=JOB_ERROR,
                    message=message,
                    error={"status": 503, "detail": message},
                )
                return
            try:
                await asyncio.wait_for(
                    download_slots.acquire(), timeout=min(remaining, 0.75)
                )
                slot_acquired = True
                break
            except asyncio.TimeoutError:
                if await _cancel_requested_safe(job_store, job_id):
                    await _write_terminal(
                        job_store,
                        job_id,
                        status=JOB_CANCELLED,
                        message="Cancelled.",
                        cancel_requested=True,
                    )
                    return

        if await _cancel_requested_safe(job_store, job_id):
            await _write_terminal(
                job_store,
                job_id,
                status=JOB_CANCELLED,
                message="Cancelled.",
                cancel_requested=True,
            )
            return

        await update_job(
            status=JOB_FETCHING,
            message="Fetching video…",
            progress=None,
            updated_at=time.time(),
        )
        watcher_task = asyncio.create_task(watcher())

        deadline = time.monotonic() + settings.download_timeout_seconds

        # Preflight: fetch metadata, show a preview, and reject oversized files
        # before spending time on the full download.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DownloadError(
                504, "That download took too long, so it was cancelled. Try a shorter video."
            )
        info = await asyncio.to_thread(
            fetch_video_info,
            url,
            timeout=min(_METADATA_TIMEOUT_SECONDS, remaining),
            cancel_event=cancel_event,
        )
        if cancel_event.is_set():
            raise DownloadCancelled()

        estimated_bytes = info.estimated_sizes.get(quality.value)
        preview = {
            "title": info.title,
            "thumbnail": info.thumbnail,
            "duration_seconds": info.duration_seconds,
            "uploader": info.uploader,
            "site": info.site,
            "estimated_bytes": estimated_bytes,
        }
        await update_job(preview=preview, updated_at=time.time())

        max_bytes = settings.max_filesize_mb * 1024 * 1024
        if estimated_bytes is not None and estimated_bytes > max_bytes:
            raise DownloadError(
                413,
                (
                    f"That video at {quality.label} is estimated to be larger than "
                    f"the {settings.max_filesize_mb} MB limit. Try a lower quality."
                ),
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DownloadError(
                504, "That download took too long, so it was cancelled. Try a shorter video."
            )
        prepared = await asyncio.to_thread(
            download_video,
            url,
            downloads_root,
            quality=quality,
            timeout=remaining,
            cancel_event=cancel_event,
            progress_callback=live.update,
        )

        if cancel_event.is_set() or await _cancel_requested_safe(job_store, job_id):
            raise DownloadCancelled()

        # Stop progress writes and switch the UI to the finishing stage.
        live.set_finishing()
        await stop_progress_watcher()
        await update_job(
            status=JOB_FINISHING,
            message="Finishing up…",
            progress=None,
            cancel_requested=False,
            updated_at=time.time(),
        )

        if cancel_event.is_set() or await _cancel_requested_safe(job_store, job_id):
            raise DownloadCancelled()

        if use_blob:
            assert signing_key is not None
            filename = prepared.filename
            media_type = prepared.media_type
            size_bytes = prepared.size_bytes
            job_dir = prepared.job_dir
            expires_at_epoch = int(time.time()) + settings.download_ttl_seconds
            pathname = pathname_for_download(
                expires_at_epoch,
                uuid.uuid4().hex,
                filename,
            )
            uploaded_pathname = pathname
            try:
                await upload_blob_download(
                    prepared.path,
                    pathname,
                    media_type=media_type,
                    size_bytes=size_bytes,
                )
            except StorageError as exc:
                raise DownloadError(503, exc.message) from exc
            finally:
                prepared = None
                await asyncio.to_thread(
                    shutil.rmtree, job_dir, ignore_errors=True
                )
            if cancel_event.is_set() or await _cancel_requested_safe(
                job_store, job_id
            ):
                raise DownloadCancelled()
            token = sign_token(
                DownloadToken(
                    pathname=pathname,
                    filename=filename,
                    media_type=media_type,
                    size_bytes=size_bytes,
                    expires_at=expires_at_epoch,
                ),
                signing_key,
            )
            result = {
                "filename": filename,
                "size_bytes": size_bytes,
                "media_type": media_type,
                "download_url": f"/api/files/{token}",
                "expires_in_seconds": settings.download_ttl_seconds,
                "expires_at": datetime.fromtimestamp(
                    expires_at_epoch, tz=timezone.utc
                ).isoformat(),
            }
        else:
            record = local_store.register(
                path=prepared.path,
                job_dir=prepared.job_dir,
                filename=prepared.filename,
                media_type=prepared.media_type,
                size_bytes=prepared.size_bytes,
            )
            result = {
                "filename": record.filename,
                "size_bytes": record.size_bytes,
                "media_type": record.media_type,
                "download_url": f"/api/files/{record.token}",
                "expires_in_seconds": settings.download_ttl_seconds,
                "expires_at": datetime.fromtimestamp(
                    record.expires_at, tz=timezone.utc
                ).isoformat(),
            }
            prepared = None  # owned by the local store now

        await update_job(
            status=JOB_READY,
            message="Ready",
            result=result,
            error=None,
            progress=None,
            updated_at=time.time(),
        )
        uploaded_pathname = None

    except DownloadCancelled:
        await stop_progress_watcher()
        await cleanup_prepared()
        await _write_terminal(
            job_store,
            job_id,
            status=JOB_CANCELLED,
            message="Cancelled.",
            cancel_requested=True,
        )
    except DownloadError as exc:
        await stop_progress_watcher()
        await cleanup_prepared()
        if cancel_event.is_set() or await _cancel_requested_safe(job_store, job_id):
            await _write_terminal(
                job_store,
                job_id,
                status=JOB_CANCELLED,
                message="Cancelled.",
                cancel_requested=True,
            )
        else:
            await _write_terminal(
                job_store,
                job_id,
                status=JOB_ERROR,
                message=exc.message,
                error={"status": exc.status_code, "detail": exc.message},
            )
    except asyncio.CancelledError:
        await stop_progress_watcher()
        await cleanup_prepared()
        raise
    except Exception:
        logger.exception("Unexpected error while running download job %s", job_id)
        await stop_progress_watcher()
        await cleanup_prepared()
        message = "Something went wrong while preparing that video."
        await _write_terminal(
            job_store,
            job_id,
            status=JOB_ERROR,
            message=message,
            error={"status": 500, "detail": message},
        )
    finally:
        await stop_progress_watcher()
        if slot_acquired:
            download_slots.release()
