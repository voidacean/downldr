from __future__ import annotations

import asyncio
import hmac
import logging
import shutil
import time
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask

from .blob_storage import (
    StorageError,
    StorageNotConfiguredError,
    StorageNotFoundError,
    cleanup_expired_downloads as cleanup_expired_blobs,
    delete_download as delete_blob_download,
    open_download as open_blob_download,
    pathname_for_download,
    upload_download as upload_blob_download,
)
from .config import STATIC_DIR, settings
from .downloader import DownloadError, download_video
from .ratelimit import SlidingWindowRateLimiter
from .store import DownloadStore
from .tokens import DownloadToken, TokenError, TokenExpired, sign_token, verify_token

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("downldr")

MAX_REQUEST_BODY_BYTES = 16 * 1024
USE_BLOB_STORAGE = settings.storage_backend == "blob"
NOT_FOUND_DETAIL = "That download link is invalid or has expired."

store = DownloadStore(settings.data_dir / "downloads")
download_slots = asyncio.Semaphore(settings.max_concurrent_downloads)
rate_limiter = SlidingWindowRateLimiter(
    limit=settings.rate_limit_requests,
    window_seconds=settings.rate_limit_window_seconds,
)


class DownloadRequest(BaseModel):
    url: str = ""


class DownloadResponse(BaseModel):
    filename: str
    size_bytes: int
    download_url: str
    expires_in_seconds: int
    expires_at: str


def _client_ip(request: Request) -> str:
    if settings.trust_proxy or settings.is_vercel:
        for header in ("x-vercel-forwarded-for", "x-forwarded-for", "x-real-ip"):
            forwarded = request.headers.get(header)
            if forwarded:
                first = forwarded.split(",", 1)[0].strip()
                if first:
                    return first
    return request.client.host if request.client else "unknown"


def _humanize_seconds(seconds: int) -> str:
    if seconds >= 60:
        minutes = (seconds + 59) // 60
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    return f"{seconds} second{'s' if seconds != 1 else ''}"


def _signing_key() -> bytes:
    if not settings.signing_secret:
        logger.error("DOWNLDR_SIGNING_SECRET is not configured")
        raise StorageNotConfiguredError(
            "Download storage isn't configured on this server."
        )
    return settings.signing_secret.encode("utf-8")


def _content_disposition(filename: str) -> str:
    safe = "".join(
        char for char in filename if ord(char) >= 32 and ord(char) != 127
    ).strip() or "download"
    fallback = (
        safe.encode("ascii", "replace")
        .decode("ascii")
        .replace('"', "_")
        .replace("\\", "_")
    )
    encoded = quote(safe, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


async def _cleanup_loop() -> None:
    while True:
        await asyncio.sleep(settings.cleanup_interval_seconds)
        try:
            await asyncio.to_thread(store.cleanup_expired)
        except Exception:
            logger.exception("Cleanup pass failed")


@asynccontextmanager
async def lifespan(_: FastAPI):
    if USE_BLOB_STORAGE:
        if not settings.signing_secret:
            logger.error(
                "DOWNLDR_SIGNING_SECRET is not set; downloads will fail until it is configured."
            )
        if not settings.cron_secret:
            logger.warning(
                "CRON_SECRET is not set; the automatic blob cleanup endpoint is disabled."
            )
    await asyncio.to_thread(store.cleanup_orphans)
    task = None
    if not USE_BLOB_STORAGE:
        task = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await asyncio.to_thread(store.cleanup_all)


app = FastAPI(
    title="downldr",
    description="Paste a video URL and get a temporary download link.",
    version="0.1.0",
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def reject_oversized_requests(request: Request, call_next):
    if request.method == "POST" and request.url.path == "/api/download":
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                too_large = int(content_length) > MAX_REQUEST_BODY_BYTES
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Invalid Content-Length header."},
                )
            if too_large:
                return JSONResponse(
                    status_code=413,
                    content={"detail": "Request body is too large."},
                )
    return await call_next(request)


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "index.html",
        media_type="text/html",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/download", response_model=DownloadResponse)
async def create_download(payload: DownloadRequest, request: Request) -> DownloadResponse:
    allowed, retry_after = rate_limiter.allow(_client_ip(request))
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=(
                "Too many download requests. "
                f"Try again in about {_humanize_seconds(retry_after)}."
            ),
            headers={"Retry-After": str(retry_after)},
        )

    signing_key: bytes | None = None
    if USE_BLOB_STORAGE:
        try:
            signing_key = _signing_key()
        except StorageError as exc:
            raise HTTPException(status_code=503, detail=exc.message) from exc

    try:
        await asyncio.wait_for(
            download_slots.acquire(),
            timeout=settings.queue_timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            status_code=503,
            detail="The server is busy right now. Try again in a moment.",
            headers={"Retry-After": "10"},
        ) from exc

    try:
        try:
            prepared = await asyncio.to_thread(download_video, payload.url, store.root)
        except DownloadError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        except Exception as exc:
            logger.exception("Unexpected error while preparing download")
            raise HTTPException(
                status_code=500,
                detail="Something went wrong while preparing that video.",
            ) from exc
    finally:
        download_slots.release()

    if USE_BLOB_STORAGE:
        assert signing_key is not None
        expires_at = int(time.time()) + settings.download_ttl_seconds
        pathname = pathname_for_download(
            expires_at,
            uuid.uuid4().hex,
            prepared.filename,
        )
        try:
            await upload_blob_download(
                prepared.path,
                pathname,
                media_type=prepared.media_type,
                size_bytes=prepared.size_bytes,
            )
        except StorageError as exc:
            raise HTTPException(status_code=503, detail=exc.message) from exc
        finally:
            await asyncio.to_thread(shutil.rmtree, prepared.job_dir, ignore_errors=True)

        token = sign_token(
            DownloadToken(
                pathname=pathname,
                filename=prepared.filename,
                media_type=prepared.media_type,
                size_bytes=prepared.size_bytes,
                expires_at=expires_at,
            ),
            signing_key,
        )
        return DownloadResponse(
            filename=prepared.filename,
            size_bytes=prepared.size_bytes,
            download_url=f"/api/files/{token}",
            expires_in_seconds=settings.download_ttl_seconds,
            expires_at=datetime.fromtimestamp(expires_at, tz=timezone.utc).isoformat(),
        )

    record = store.register(
        path=prepared.path,
        job_dir=prepared.job_dir,
        filename=prepared.filename,
        media_type=prepared.media_type,
        size_bytes=prepared.size_bytes,
    )
    return DownloadResponse(
        filename=record.filename,
        size_bytes=record.size_bytes,
        download_url=f"/api/files/{record.token}",
        expires_in_seconds=settings.download_ttl_seconds,
        expires_at=datetime.fromtimestamp(record.expires_at, tz=timezone.utc).isoformat(),
    )


async def _get_blob_file(token: str) -> Response:
    try:
        signing_key = _signing_key()
    except StorageError as exc:
        raise HTTPException(status_code=503, detail=exc.message) from exc

    try:
        payload = verify_token(token, signing_key)
    except TokenExpired as exc:
        return JSONResponse(
            status_code=404,
            content={"detail": NOT_FOUND_DETAIL},
            background=BackgroundTask(delete_blob_download, exc.payload.pathname),
        )
    except TokenError as exc:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL) from exc

    try:
        stack, download = await open_blob_download(payload.pathname)
    except StorageNotFoundError as exc:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL) from exc
    except StorageError as exc:
        raise HTTPException(status_code=503, detail=exc.message) from exc

    headers = {
        "Content-Disposition": _content_disposition(payload.filename),
        "Content-Length": str(payload.size_bytes),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return StreamingResponse(
        download,
        media_type=payload.media_type,
        headers=headers,
        background=BackgroundTask(stack.aclose),
    )


@app.get("/api/files/{token}")
async def get_file(token: str) -> Response:
    if USE_BLOB_STORAGE:
        return await _get_blob_file(token)

    if not token or len(token) > 128:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)

    record = await asyncio.to_thread(store.get, token)
    if record is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)

    try:
        return FileResponse(
            record.path,
            filename=record.filename,
            media_type=record.media_type,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
    except OSError as exc:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL) from exc


@app.get("/api/cron/cleanup")
async def cron_cleanup(request: Request) -> dict[str, object]:
    secret = settings.cron_secret
    provided = request.headers.get("authorization", "").strip().encode("utf-8", "replace")
    expected = f"Bearer {secret}".encode("utf-8") if secret else b""
    if not secret or not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=401,
            detail="Unauthorized.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if USE_BLOB_STORAGE:
        try:
            deleted = await cleanup_expired_blobs()
        except StorageError as exc:
            raise HTTPException(status_code=503, detail=exc.message) from exc
        return {"ok": True, "deleted": deleted}

    deleted = await asyncio.to_thread(store.cleanup_expired)
    orphaned = await asyncio.to_thread(store.cleanup_orphans)
    return {"ok": True, "deleted": deleted, "orphaned": orphaned}
