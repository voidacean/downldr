from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import STATIC_DIR, settings
from .downloader import DownloadError, download_video
from .ratelimit import SlidingWindowRateLimiter
from .store import DownloadStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("downldr")

MAX_REQUEST_BODY_BYTES = 16 * 1024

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
    if settings.trust_proxy:
        forwarded = request.headers.get("x-forwarded-for")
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


async def _cleanup_loop() -> None:
    while True:
        await asyncio.sleep(settings.cleanup_interval_seconds)
        try:
            await asyncio.to_thread(store.cleanup_expired)
        except Exception:
            logger.exception("Cleanup pass failed")


@asynccontextmanager
async def lifespan(_: FastAPI):
    await asyncio.to_thread(store.cleanup_orphans)
    task = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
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


@app.get("/api/files/{token}", response_class=FileResponse)
async def get_file(token: str) -> FileResponse:
    if not token or len(token) > 128:
        raise HTTPException(status_code=404, detail="That download link is invalid or has expired.")

    record = await asyncio.to_thread(store.get, token)
    if record is None:
        raise HTTPException(status_code=404, detail="That download link is invalid or has expired.")

    try:
        return FileResponse(
            record.path,
            filename=record.filename,
            media_type=record.media_type,
            headers={"Cache-Control": "no-store"},
        )
    except OSError as exc:
        raise HTTPException(
            status_code=404,
            detail="That download link is invalid or has expired.",
        ) from exc
