"""Vercel Blob storage backend for serverless deployments.

Files are streamed into a private Blob store and served back through the
function so expired links are enforced server-side. Pathnames embed the link
expiry so cleanup does not need separate metadata.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from .config import settings

logger = logging.getLogger("downldr.blob")

BLOB_PREFIX = "downldr/"
_CLEANUP_GRACE_SECONDS = 300
_UPLOAD_CHUNK_SIZE = 64 * 1024
_SUFFIX_RE = re.compile(r"\.[a-z0-9]{1,10}")


class StorageError(Exception):
    """A storage failure that can be shown to the user."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class StorageNotConfiguredError(StorageError):
    """The storage backend is missing required configuration or credentials."""


class StorageNotFoundError(StorageError):
    """The requested stored file does not exist."""


def _blob_module() -> Any:
    try:
        from vercel import blob
    except ImportError as exc:
        raise StorageNotConfiguredError(
            "Download storage isn't available on this server."
        ) from exc
    return blob


def pathname_for_download(expires_at: int, job_id: str, filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    if not _SUFFIX_RE.fullmatch(suffix):
        suffix = ""
    return f"{BLOB_PREFIX}{int(expires_at)}/{job_id}{suffix}"


def expires_at_from_pathname(pathname: str) -> int | None:
    parts = pathname.split("/")
    if len(parts) < 3 or f"{parts[0]}/" != BLOB_PREFIX:
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


async def _file_chunks(path: Path):
    handle = await asyncio.to_thread(path.open, "rb")
    try:
        while True:
            chunk = await asyncio.to_thread(handle.read, _UPLOAD_CHUNK_SIZE)
            if not chunk:
                break
            yield chunk
    finally:
        await asyncio.to_thread(handle.close)


async def upload_download(
    path: Path,
    pathname: str,
    *,
    media_type: str,
    size_bytes: int,
) -> None:
    """Upload a prepared local file to Vercel Blob."""
    blob = _blob_module()
    try:
        await blob.put_blob(
            pathname,
            _file_chunks(path),
            access=settings.blob_access,
            content_length=size_bytes,
            content_type=media_type,
            # Vercel Blob requires at least one minute. Keep the CDN copy
            # short-lived since these files are temporary.
            cache_control_max_age=60,
        )
    except blob.BlobCredentialsError as exc:
        logger.error("Vercel Blob credentials are missing or invalid: %s", exc)
        raise StorageNotConfiguredError(
            "Download storage isn't configured on this server."
        ) from exc
    except blob.BlobError as exc:
        logger.error("Vercel Blob upload failed: %s", exc)
        raise StorageError(
            "Download storage is temporarily unavailable. Try again in a moment."
        ) from exc
    except Exception as exc:
        logger.exception("Unexpected error while uploading to Vercel Blob")
        raise StorageError(
            "Download storage is temporarily unavailable. Try again in a moment."
        ) from exc


async def open_download(pathname: str) -> tuple[AsyncExitStack, Any]:
    """Open a streaming download for a stored blob.

    The caller is responsible for closing the returned ``AsyncExitStack`` once
    the response has finished streaming.
    """
    blob = _blob_module()
    stack = AsyncExitStack()
    try:
        download = await stack.enter_async_context(
            blob.stream_blob(pathname, access=settings.blob_access)
        )
    except blob.BlobNotFoundError as exc:
        await stack.aclose()
        raise StorageNotFoundError("That download link is invalid or has expired.") from exc
    except blob.BlobCredentialsError as exc:
        await stack.aclose()
        logger.error("Vercel Blob credentials are missing or invalid: %s", exc)
        raise StorageNotConfiguredError(
            "Download storage isn't configured on this server."
        ) from exc
    except blob.BlobError as exc:
        await stack.aclose()
        logger.error("Vercel Blob download failed: %s", exc)
        raise StorageError(
            "Download storage is temporarily unavailable. Try again in a moment."
        ) from exc
    except Exception as exc:
        await stack.aclose()
        if isinstance(exc, StorageError):
            raise
        logger.exception("Unexpected error while opening Vercel Blob download")
        raise StorageError(
            "Download storage is temporarily unavailable. Try again in a moment."
        ) from exc
    return stack, download


async def delete_download(pathname: str) -> None:
    """Best-effort delete used for expired links and cleanup tasks."""
    try:
        blob = _blob_module()
        await blob.delete_blob(pathname)
    except StorageError:
        return
    except Exception:
        logger.warning("Failed to delete blob %s", pathname, exc_info=True)


async def cleanup_expired_downloads() -> int:
    """Delete blobs whose signed link expired before the cleanup grace window."""
    blob = _blob_module()
    cutoff = time.time() - _CLEANUP_GRACE_SECONDS
    expired: list[str] = []
    try:
        async for item in blob.query_blobs(prefix=BLOB_PREFIX):
            expires_at = expires_at_from_pathname(item.pathname)
            if expires_at is not None and expires_at <= cutoff:
                expired.append(item.pathname)
        for start in range(0, len(expired), 1000):
            await blob.delete_blob(expired[start : start + 1000])
    except blob.BlobCredentialsError as exc:
        logger.error("Vercel Blob credentials are missing or invalid: %s", exc)
        raise StorageNotConfiguredError(
            "Download storage isn't configured on this server."
        ) from exc
    except blob.BlobError as exc:
        logger.error("Vercel Blob cleanup failed: %s", exc)
        raise StorageError("Couldn't clean up expired downloads right now.") from exc
    except Exception as exc:
        logger.exception("Unexpected error while cleaning up Vercel Blob downloads")
        raise StorageError("Couldn't clean up expired downloads right now.") from exc

    deleted = len(expired)
    if deleted:
        logger.info("Removed %s expired blob download(s)", deleted)
    return deleted
