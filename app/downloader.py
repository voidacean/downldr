"""Safe wrapper around the yt-dlp command line tool."""

from __future__ import annotations

import logging
import mimetypes
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .config import BASE_DIR, settings
from .security import URLValidationError, validate_url

logger = logging.getLogger("downldr.downloader")

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_TEMP_SUFFIXES = (".part", ".ytdl", ".temp", ".tmp")
_BUNDLED_QJS = BASE_DIR / "bin" / "qjs-linux-x86_64"


class DownloadError(Exception):
    """An error that can be shown to the user with an HTTP status code."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass(frozen=True)
class PreparedDownload:
    path: Path
    job_dir: Path
    filename: str
    media_type: str
    size_bytes: int


def _ensure_executable(path: Path) -> str | None:
    """Return an executable path, copying to /tmp if the bundle lost exec bits."""
    try:
        if not path.is_file():
            return None
        if os.access(path, os.X_OK):
            return str(path)
        target_dir = Path(tempfile.gettempdir()) / "downldr-bin"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / path.name
        if target.is_file() and target.stat().st_size == path.stat().st_size:
            if not os.access(target, os.X_OK):
                target.chmod(0o755)
            return str(target)
        temp_target = target_dir / f".{path.name}.{uuid.uuid4().hex}.tmp"
        shutil.copy2(path, temp_target)
        temp_target.chmod(0o755)
        os.replace(temp_target, target)
        return str(target)
    except OSError:
        logger.warning("Could not make %s executable", path, exc_info=True)
        return None


@lru_cache(maxsize=1)
def _resolve_ffmpeg() -> str | None:
    candidates: list[Path] = []
    try:
        import imageio_ffmpeg

        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled:
            candidates.append(Path(bundled))
    except Exception:
        logger.debug("Bundled ffmpeg lookup failed", exc_info=True)

    system = shutil.which("ffmpeg")
    if system:
        candidates.append(Path(system))

    for candidate in candidates:
        executable = _ensure_executable(candidate)
        if executable is not None:
            return executable
    return None


@lru_cache(maxsize=1)
def _resolve_js_runtime_args() -> tuple[str, ...]:
    # yt-dlp enables Deno by default. Fall back to a known-compatible bundled
    # QuickJS build, then to system runtimes, so JS challenges can still be
    # solved on Vercel where only the bundled binary is available.
    if shutil.which("deno") is not None:
        return ()

    if (
        sys.platform.startswith("linux")
        and platform.machine().lower() in {"x86_64", "amd64"}
        and _BUNDLED_QJS.is_file()
    ):
        qjs = _ensure_executable(_BUNDLED_QJS)
        if qjs is not None:
            return ("--js-runtimes", f"quickjs:{qjs}")

    for runtime in ("node", "bun", "quickjs"):
        if shutil.which(runtime) is not None:
            return ("--js-runtimes", runtime)
    return ()


def download_video(raw_url: str, downloads_root: Path) -> PreparedDownload:
    """Validate the URL and fetch the video into a fresh per-job directory."""
    try:
        url = validate_url(raw_url)
    except URLValidationError as exc:
        raise DownloadError(400, str(exc)) from exc

    downloads_root.mkdir(parents=True, exist_ok=True)
    job_dir = downloads_root / uuid.uuid4().hex
    job_dir.mkdir(mode=0o700)

    try:
        _run_ytdlp(url, job_dir)
        path = _find_downloaded_file(job_dir)
        size_bytes = path.stat().st_size
        max_bytes = settings.max_filesize_mb * 1024 * 1024
        if size_bytes > max_bytes:
            raise DownloadError(
                413,
                f"That video is larger than the {settings.max_filesize_mb} MB limit.",
            )
        filename = path.name
        media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return PreparedDownload(
            path=path,
            job_dir=job_dir,
            filename=filename,
            media_type=media_type,
            size_bytes=size_bytes,
        )
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise


def _run_ytdlp(url: str, job_dir: Path) -> None:
    height = settings.max_height
    ffmpeg = _resolve_ffmpeg()
    ffmpeg_args = ["--ffmpeg-location", ffmpeg] if ffmpeg else []
    if ffmpeg:
        # Prefer MP4 up to the configured height so downloads stay fast and
        # reasonably sized instead of grabbing 4K streams.
        format_selector = (
            f"bv*[ext=mp4][height<={height}]+ba[ext=m4a]/"
            f"b[ext=mp4][height<={height}]/"
            f"bv*[height<={height}]+ba/b[height<={height}]/"
            "bv*+ba/b"
        )
        format_args = [
            "--format",
            format_selector,
            "--merge-output-format",
            "mp4",
        ]
    else:
        format_args = ["--format", f"b[ext=mp4][height<={height}]/b[height<={height}]/b"]

    js_args = list(_resolve_js_runtime_args())

    cookies_args: list[str] = []
    if settings.cookies_file is not None:
        if settings.cookies_file.is_file():
            cookies_args = ["--cookies", str(settings.cookies_file)]
        else:
            logger.warning("Configured cookies file does not exist: %s", settings.cookies_file)

    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-config",
        "--no-cache-dir",
        "--no-playlist",
        "--playlist-items",
        "1",
        "--no-progress",
        "--no-mtime",
        "--restrict-filenames",
        "--trim-filenames",
        "140",
        "--socket-timeout",
        "20",
        "--retries",
        "3",
        "--max-filesize",
        f"{settings.max_filesize_mb}M",
        "--output",
        str(job_dir / "%(title)s [%(id)s].%(ext)s"),
        *ffmpeg_args,
        *format_args,
        *js_args,
        *cookies_args,
        "--",
        url,
    ]

    logger.info("Fetching video metadata/download for %s", url)
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        raise DownloadError(500, "The downloader isn't available on this server.") from exc

    try:
        stdout, stderr = proc.communicate(timeout=settings.download_timeout_seconds)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        raise DownloadError(
            504,
            "That download took too long, so it was cancelled. Try a shorter video.",
        )
    except Exception:
        _kill_process_group(proc)
        raise

    if proc.returncode != 0:
        output = f"{stderr}\n{stdout}"
        logger.warning("yt-dlp failed (exit %s): %s", proc.returncode, _tail(output))
        status_code, message = _friendly_error(output)
        raise DownloadError(status_code, message)


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        proc.communicate(timeout=5)
    except Exception:
        pass


def _find_downloaded_file(job_dir: Path) -> Path:
    root = job_dir.resolve()
    candidates: list[Path] = []
    for path in job_dir.rglob("*"):
        if not path.is_file():
            continue
        if path.name.startswith(".") or path.name.endswith(_TEMP_SUFFIXES):
            continue
        resolved = path.resolve()
        if root not in resolved.parents:
            continue
        candidates.append(resolved)

    if not candidates:
        raise DownloadError(502, "The download finished without producing a file.")
    # Normally there is exactly one file; pick the largest if leftovers exist.
    candidates.sort(key=lambda item: item.stat().st_size, reverse=True)
    return candidates[0]


def _friendly_error(output: str) -> tuple[int, str]:
    text = _ANSI_RE.sub("", output).lower()

    if "max-filesize" in text or "larger than max-filesize" in text:
        return 413, f"That video is larger than the {settings.max_filesize_mb} MB limit."
    if "unsupported url" in text:
        return 422, "That link isn't supported. Try a direct link to a video page."
    if any(
        needle in text
        for needle in (
            "video unavailable",
            "private video",
            "this video is not available",
            "this video has been removed",
            "has been removed by",
            "not available in your country",
            "members-only",
            "age-restricted",
            "http error 404",
            "404: not found",
        )
    ):
        return 422, "That video is unavailable, private, or region-restricted."
    if any(
        needle in text
        for needle in (
            "sign in to confirm",
            "not a bot",
            "login required",
            "use --cookies",
            "requires authentication",
            "please sign in",
        )
    ):
        return 502, "That site is asking for a sign-in or blocking automated downloads right now."
    if any(
        needle in text
        for needle in (
            "timed out",
            "connection reset",
            "unable to download webpage",
            "temporary failure",
            "network is unreachable",
            "name or service not known",
        )
    ):
        return 502, "The video site couldn't be reached. Try again in a moment."
    if "requested format is not available" in text:
        return 502, "No downloadable format was available for that video."
    return 502, "Could not download that video. It may be unsupported, unavailable, or blocked."


def _tail(text: str, limit: int = 2000) -> str:
    cleaned = _ANSI_RE.sub("", text).strip()
    return cleaned[-limit:]
