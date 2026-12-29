from __future__ import annotations

import asyncio
import hmac
import html
import json
import logging
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape as xml_escape

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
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
)
from .config import STATIC_DIR, settings
from .jobs import (
    JOB_ERROR,
    TERMINAL_STATUSES,
    create_job_store,
    is_valid_job_id,
    job_max_runtime_seconds,
    public_job,
)
from .qualities import (
    QualityError,
    available_qualities,
    default_quality,
    resolve_quality,
)
from .ratelimit import SlidingWindowRateLimiter
from .runner import new_job_record, run_download_job, schedule_background
from .security import URLValidationError, validate_url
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
JOB_NOT_FOUND_DETAIL = "That download job is invalid or has expired."

store = DownloadStore(settings.data_dir / "downloads")
job_store = create_job_store(settings.storage_backend)
download_slots = asyncio.Semaphore(settings.max_concurrent_downloads)
rate_limiter = SlidingWindowRateLimiter(
    limit=settings.rate_limit_requests,
    window_seconds=settings.rate_limit_window_seconds,
)


class DownloadRequest(BaseModel):
    url: str = ""
    quality: str = ""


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


def _site_url(request: Request) -> str:
    fallback = str(request.base_url).rstrip("/")
    candidate = (settings.site_url or fallback).strip()
    if not candidate:
        return fallback
    if "://" not in candidate:
        candidate = f"https://{candidate}"
    candidate = candidate.rstrip("/")
    parts = urlsplit(candidate)
    try:
        parts.port
    except ValueError:
        return fallback
    invalid = (
        parts.scheme.lower() not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in {"", "/"}
        or bool(parts.query)
        or bool(parts.fragment)
        or any(char in candidate for char in '<>" \t\r\n')
        or any(ord(char) < 32 for char in candidate)
    )
    if invalid:
        return fallback
    return f"{parts.scheme.lower()}://{parts.netloc}"


def _render_quality_options() -> str:
    default_value = default_quality()
    options: list[str] = []
    for quality in available_qualities():
        value = html.escape(quality.value, quote=True)
        label = html.escape(quality.label, quote=True)
        checked = " checked" if quality.value == default_value else ""
        options.append(
            '<label class="quality-option">'
            f'<input type="radio" name="quality" value="{value}"{checked}>'
            f"<span>{label}</span>"
            "</label>"
        )
    return "\n            ".join(options)


def _render_hint() -> str:
    text = (
        f"Links expire after {_humanize_seconds(settings.download_ttl_seconds)}. "
        f"Downloads time out after {_humanize_seconds(settings.download_timeout_seconds)} "
        f"and files over {settings.max_filesize_mb} MB are rejected. "
        "Only download content you have the right to save."
    )
    return html.escape(text)


def _render_index(site_url: str) -> str:
    template = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    canonical = html.escape(f"{site_url}/", quote=True)
    json_url = json.dumps(f"{site_url}/")[1:-1].replace("<", "\\u003c")
    return (
        template.replace("__CANONICAL_URL__", canonical)
        .replace("__JSONLD_URL__", json_url)
        .replace("__QUALITY_OPTIONS__", _render_quality_options())
        .replace("__MAX_WAIT_SECONDS__", str(int(job_max_runtime_seconds())))
        .replace("__HINT_TEXT__", _render_hint())
    )


async def _cleanup_loop() -> None:
    while True:
        await asyncio.sleep(settings.cleanup_interval_seconds)
        try:
            await asyncio.to_thread(store.cleanup_expired)
            await job_store.cleanup()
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
    version="0.2.0",
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def reject_oversized_requests(request: Request, call_next):
    if request.method == "POST" and request.url.path in {
        "/api/download",
        "/api/downloads",
    }:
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
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/api/") or path == "/static/index.html":
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    return response


@app.get("/", include_in_schema=False)
async def index(request: Request) -> HTMLResponse:
    return HTMLResponse(
        _render_index(_site_url(request)),
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt(request: Request) -> PlainTextResponse:
    site_url = _site_url(request)
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Disallow: /docs\n"
        "Disallow: /redoc\n"
        "Disallow: /openapi.json\n"
        "\n"
        f"Sitemap: {site_url}/sitemap.xml\n"
    )
    return PlainTextResponse(
        body,
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml(request: Request) -> Response:
    loc = xml_escape(f"{_site_url(request)}/")
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        "  <url>\n"
        f"    <loc>{loc}</loc>\n"
        "    <changefreq>weekly</changefreq>\n"
        "    <priority>1.0</priority>\n"
        "  </url>\n"
        "</urlset>\n"
    )
    return Response(
        body,
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


async def _create_job(payload: DownloadRequest, request: Request) -> JSONResponse:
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
        quality = resolve_quality(payload.quality)
    except QualityError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        url = await asyncio.to_thread(validate_url, payload.url)
    except URLValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    record = new_job_record(quality=quality.value)
    try:
        await job_store.create(record)
    except StorageError as exc:
        raise HTTPException(status_code=503, detail=exc.message) from exc

    scheduled = schedule_background(
        run_download_job(
            job_id=record.id,
            url=url,
            quality=quality,
            job_store=job_store,
            downloads_root=store.root,
            download_slots=download_slots,
            local_store=store,
            use_blob=USE_BLOB_STORAGE,
            signing_key=signing_key,
        )
    )
    if not scheduled:
        message = "Couldn't start that download right now. Try again in a moment."
        try:
            await job_store.update(
                record.id,
                status=JOB_ERROR,
                message=message,
                error={"status": 503, "detail": message},
                updated_at=time.time(),
            )
        except StorageError:
            logger.warning("Could not mark unscheduled job as error", exc_info=True)
        raise HTTPException(status_code=503, detail=message)

    return JSONResponse(
        status_code=202,
        content=public_job(record),
        headers={
            "Cache-Control": "no-store",
            "Location": f"/api/downloads/{record.id}",
        },
    )


@app.post("/api/downloads", status_code=202)
async def create_download_job(
    payload: DownloadRequest, request: Request
) -> JSONResponse:
    return await _create_job(payload, request)


@app.post("/api/download", status_code=202, include_in_schema=False)
async def create_download_alias(
    payload: DownloadRequest, request: Request
) -> JSONResponse:
    """Backwards-compatible route that now starts an asynchronous job."""
    return await _create_job(payload, request)


@app.get("/api/downloads/{job_id}")
async def get_download_job(job_id: str, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    if not is_valid_job_id(job_id):
        raise HTTPException(status_code=404, detail=JOB_NOT_FOUND_DETAIL)
    try:
        record = await job_store.get(job_id)
    except StorageError as exc:
        raise HTTPException(status_code=503, detail=exc.message) from exc
    if record is None:
        raise HTTPException(status_code=404, detail=JOB_NOT_FOUND_DETAIL)

    if (
        record.status not in TERMINAL_STATUSES
        and time.time() - record.created_at > job_max_runtime_seconds()
    ):
        message = (
            "That download took too long, so it was cancelled. Try a shorter video."
        )
        changes = {
            "status": JOB_ERROR,
            "message": message,
            "error": {"status": 504, "detail": message},
            "progress": None,
            "updated_at": time.time(),
        }
        try:
            updated = await job_store.update(job_id, **changes)
            record = updated or replace(record, **changes)
        except StorageError:
            logger.warning("Could not mark stale job %s as error", job_id, exc_info=True)
            record = replace(record, **changes)

    return public_job(record)


@app.post("/api/downloads/{job_id}/cancel")
async def cancel_download_job(job_id: str, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    if not is_valid_job_id(job_id):
        raise HTTPException(status_code=404, detail=JOB_NOT_FOUND_DETAIL)
    try:
        record = await job_store.request_cancel(job_id)
    except StorageError as exc:
        raise HTTPException(status_code=503, detail=exc.message) from exc
    if record is None:
        raise HTTPException(status_code=404, detail=JOB_NOT_FOUND_DETAIL)
    return public_job(record)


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
            jobs_deleted = await job_store.cleanup()
        except StorageError as exc:
            raise HTTPException(status_code=503, detail=exc.message) from exc
        return {"ok": True, "deleted": deleted, "jobs_deleted": jobs_deleted}

    deleted = await asyncio.to_thread(store.cleanup_expired)
    orphaned = await asyncio.to_thread(store.cleanup_orphans)
    jobs_deleted = await job_store.cleanup()
    return {
        "ok": True,
        "deleted": deleted,
        "orphaned": orphaned,
        "jobs_deleted": jobs_deleted,
    }
