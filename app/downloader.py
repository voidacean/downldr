"""Safe wrapper around the yt-dlp command line tool."""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import platform
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from .config import BASE_DIR, settings
from .qualities import Quality, available_qualities, resolve_quality
from .security import URLValidationError, validate_url

logger = logging.getLogger("downldr.downloader")

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_TEMP_SUFFIXES = (".part", ".ytdl", ".temp", ".tmp")
_BUNDLED_QJS = BASE_DIR / "bin" / "qjs-linux-x86_64"
_DL_PROGRESS_MARKER = "__DLPROGRESS__"
_PROGRESS_TEMPLATE = (
    f"download:{_DL_PROGRESS_MARKER} "
    "%(progress.downloaded_bytes)s "
    "%(progress.total_bytes)s "
    "%(progress.total_bytes_estimate)s "
    "%(progress.speed)s "
    "%(progress.eta)s "
    "%(progress._percent_str)s"
)
_POSTPROCESS_PREFIXES = (
    "[Merger]",
    "[ExtractAudio]",
    "[VideoConvertor]",
    "[FixupM4a]",
    "[FixupM3u8]",
    "[EmbedThumbnail]",
    "[Metadata]",
    "[ModifyChapters]",
)
_MAX_STDOUT_CAPTURE_CHARS = 32 * 1024 * 1024
_MAX_LOG_CAPTURE_CHARS = 256 * 1024


class DownloadError(Exception):
    """An error that can be shown to the user with an HTTP status code."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class DownloadCancelled(Exception):
    """Raised internally when a running download is cancelled."""


@dataclass(frozen=True)
class DownloadProgress:
    stage: str = "fetching"
    percent: float | None = None
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    speed_bps: float | None = None
    eta_seconds: int | None = None


@dataclass(frozen=True)
class VideoInfo:
    title: str | None
    thumbnail: str | None
    duration_seconds: int | None
    uploader: str | None
    site: str | None
    estimated_sizes: dict[str, int | None]


@dataclass(frozen=True)
class PreparedDownload:
    path: Path
    job_dir: Path
    filename: str
    media_type: str
    size_bytes: int


@dataclass(frozen=True)
class _ProcessResult:
    returncode: int
    stdout: str
    stderr: str


class _TextTail:
    """Keep only the last ``limit`` characters of text."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._chunks: list[str] = []
        self._size = 0

    def add(self, text: str) -> None:
        if len(text) >= self._limit:
            self._chunks = [text[-self._limit :]]
            self._size = self._limit
            return
        self._chunks.append(text)
        self._size += len(text)
        while self._size > self._limit and self._chunks:
            first = self._chunks[0]
            excess = self._size - self._limit
            if len(first) <= excess:
                self._chunks.pop(0)
                self._size -= len(first)
            else:
                self._chunks[0] = first[excess:]
                self._size -= excess

    def text(self) -> str:
        return "".join(self._chunks)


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


def _common_ytdlp_args() -> list[str]:
    args = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-config",
        "--no-cache-dir",
        "--no-playlist",
        "--playlist-items",
        "1",
        "--socket-timeout",
        "20",
        "--retries",
        "3",
        "--concurrent-fragments",
        "4",
    ]
    ffmpeg = _resolve_ffmpeg()
    if ffmpeg:
        args.extend(["--ffmpeg-location", ffmpeg])
    args.extend(_resolve_js_runtime_args())

    if settings.cookies_file is not None:
        if settings.cookies_file.is_file():
            args.extend(["--cookies", str(settings.cookies_file)])
        else:
            logger.warning(
                "Configured cookies file does not exist: %s", settings.cookies_file
            )
    return args


def _effective_height(quality: Quality) -> int:
    assert quality.height is not None
    return min(quality.height, settings.max_height)


def _format_args(quality: Quality) -> list[str]:
    ffmpeg = _resolve_ffmpeg()
    if quality.value == "audio":
        selector = "ba[ext=m4a]/ba/b" if ffmpeg else "ba[ext=m4a]/ba"
        args = ["--format", selector]
        if ffmpeg:
            args.extend(
                [
                    "--extract-audio",
                    "--audio-format",
                    "m4a",
                    "--audio-quality",
                    "0",
                ]
            )
        return args

    height = _effective_height(quality)
    if ffmpeg:
        # Prefer a combined MP4 at the requested height to skip the merge
        # step. Fall back to separate streams merged into MP4 at the same
        # height ceiling, then to any combined stream.
        selector = (
            f"b[ext=mp4][height={height}]/"
            f"bv*[ext=mp4][height<={height}]+ba[ext=m4a]/"
            f"bv*[ext=mp4][height<={height}]+ba/"
            f"bv*[height<={height}]+ba/"
            f"b[ext=mp4][height<={height}]/"
            f"b[height<={height}]/"
            "b"
        )
        return ["--format", selector, "--merge-output-format", "mp4"]
    return [
        "--format",
        f"b[ext=mp4][height={height}]/b[ext=mp4][height<={height}]/b[height<={height}]/b",
    ]


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _parse_int_or_none(value: str) -> int | None:
    if not value or value.upper() in {"NA", "N/A", "NONE"}:
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _parse_float_or_none(value: str) -> float | None:
    if not value or value.upper() in {"NA", "N/A", "NONE"}:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _parse_percent(value: str) -> float | None:
    if not value:
        return None
    try:
        number = float(value.strip().rstrip("%"))
    except ValueError:
        return None
    return max(0.0, min(100.0, number))


def _parse_progress_line(line: str) -> DownloadProgress | None:
    rest = line[len(_DL_PROGRESS_MARKER) :].strip()
    parts = rest.split()
    if len(parts) < 6:
        return None
    downloaded = _parse_int_or_none(parts[0])
    total = _parse_int_or_none(parts[1]) or _parse_int_or_none(parts[2])
    speed = _parse_float_or_none(parts[3])
    eta = _parse_int_or_none(parts[4])
    percent = _parse_percent(parts[5])
    if percent is None and downloaded is not None and total:
        percent = min(100.0, downloaded / total * 100.0)
    return DownloadProgress(
        stage="fetching",
        percent=percent,
        downloaded_bytes=downloaded,
        total_bytes=total,
        speed_bps=speed,
        eta_seconds=eta,
    )


def _is_postprocess_line(line: str) -> bool:
    stripped = _ANSI_RE.sub("", line).lstrip()
    return stripped.startswith(_POSTPROCESS_PREFIXES)


def _run_process(
    cmd: list[str],
    *,
    timeout: float,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[DownloadProgress], None] | None = None,
    capture_stdout: bool = False,
    timeout_message: str = "That download took too long, so it was cancelled. Try a shorter video.",
) -> _ProcessResult:
    if timeout <= 0:
        raise DownloadError(504, timeout_message)
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
    except OSError as exc:
        raise DownloadError(500, "The downloader isn't available on this server.") from exc

    line_queue: queue.Queue[tuple[str, str | None]] = queue.Queue()

    def _reader(stream: Any, name: str) -> None:
        try:
            for line in iter(stream.readline, ""):
                line_queue.put((name, line))
        except Exception:
            logger.debug("yt-dlp output reader stopped", exc_info=True)
        finally:
            try:
                stream.close()
            except Exception:
                pass
            line_queue.put((name, None))

    readers = [
        threading.Thread(
            target=_reader, args=(proc.stdout, "stdout"), daemon=True, name="ytdlp-stdout"
        ),
        threading.Thread(
            target=_reader, args=(proc.stderr, "stderr"), daemon=True, name="ytdlp-stderr"
        ),
    ]
    for reader in readers:
        reader.start()

    stdout_buffer = _TextTail(
        _MAX_STDOUT_CAPTURE_CHARS if capture_stdout else _MAX_LOG_CAPTURE_CHARS
    )
    stderr_buffer = _TextTail(_MAX_LOG_CAPTURE_CHARS)
    open_streams = 2
    started = time.monotonic()

    try:
        while True:
            try:
                name, line = line_queue.get(timeout=0.15)
            except queue.Empty:
                name, line = "", None
            else:
                if line is None:
                    open_streams -= 1
                elif name == "stdout":
                    clean_line = _ANSI_RE.sub("", line)
                    if progress_callback is not None and clean_line.startswith(
                        _DL_PROGRESS_MARKER
                    ):
                        progress = _parse_progress_line(clean_line)
                        if progress is not None:
                            progress_callback(progress)
                    else:
                        if progress_callback is not None and _is_postprocess_line(clean_line):
                            progress_callback(DownloadProgress(stage="finishing"))
                        stdout_buffer.add(line)
                else:
                    if progress_callback is not None and _is_postprocess_line(line):
                        progress_callback(DownloadProgress(stage="finishing"))
                    stderr_buffer.add(line)

            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelled()
            if time.monotonic() - started > timeout:
                raise DownloadError(504, timeout_message)
            if proc.poll() is not None and open_streams <= 0:
                break

        proc.wait(timeout=5)
        return _ProcessResult(
            returncode=proc.returncode,
            stdout=stdout_buffer.text(),
            stderr=stderr_buffer.text(),
        )
    except BaseException:
        _kill_process_group(proc)
        for reader in readers:
            reader.join(timeout=1.0)
        raise


def _run_ytdlp(url: str, job_dir: Path, quality: Quality, timeout: float,
               cancel_event: threading.Event | None,
               progress_callback: Callable[[DownloadProgress], None] | None) -> None:
    cmd = [
        *_common_ytdlp_args(),
        "--no-mtime",
        "--restrict-filenames",
        "--trim-filenames",
        "140",
        "--newline",
        "--progress-template",
        _PROGRESS_TEMPLATE,
        "--max-filesize",
        f"{settings.max_filesize_mb}M",
        "--output",
        str(job_dir / "%(title)s [%(id)s].%(ext)s"),
        *_format_args(quality),
        "--",
        url,
    ]

    logger.info("Fetching video metadata/download for %s", url)
    result = _run_process(
        cmd,
        timeout=timeout,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        timeout_message=(
            "That download took too long, so it was cancelled. Try a shorter video."
        ),
    )

    if result.returncode != 0:
        output = f"{result.stderr}\n{result.stdout}"
        logger.warning("yt-dlp failed (exit %s): %s", result.returncode, _tail(output))
        status_code, message = _friendly_error(output)
        raise DownloadError(status_code, message)


def fetch_video_info(
    raw_url: str,
    *,
    timeout: float,
    cancel_event: threading.Event | None = None,
) -> VideoInfo:
    """Fetch metadata (title, thumbnail, duration, size estimates) without downloading."""
    try:
        url = validate_url(raw_url)
    except URLValidationError as exc:
        raise DownloadError(400, str(exc)) from exc

    cmd = [
        *_common_ytdlp_args(),
        "--no-warnings",
        "--simulate",
        "--dump-single-json",
        "--skip-download",
        "--",
        url,
    ]
    result = _run_process(
        cmd,
        timeout=timeout,
        cancel_event=cancel_event,
        capture_stdout=True,
        timeout_message="That link took too long to check. Try again in a moment.",
    )
    if result.returncode != 0:
        output = f"{result.stderr}\n{result.stdout}"
        logger.warning(
            "yt-dlp metadata failed (exit %s): %s", result.returncode, _tail(output)
        )
        status_code, message = _friendly_error(output)
        raise DownloadError(status_code, message)

    try:
        data = _parse_metadata_json(result.stdout)
    except (ValueError, TypeError) as exc:
        logger.warning("Could not parse yt-dlp metadata: %s", _tail(result.stdout))
        raise DownloadError(
            502, "Could not read video information from that link."
        ) from exc

    if isinstance(data.get("entries"), list):
        entries = [entry for entry in data["entries"] if isinstance(entry, dict)]
        if not entries:
            raise DownloadError(502, "That link did not contain a video.")
        data = entries[0]

    title = _clean_text(data.get("title"), 300)
    thumbnail = _safe_thumbnail(data.get("thumbnail"))
    duration_seconds = _parse_duration(data.get("duration"))
    uploader = _clean_text(data.get("uploader") or data.get("channel"), 200)
    site = _clean_text(data.get("extractor_key") or data.get("extractor"), 80)

    formats = [fmt for fmt in (data.get("formats") or []) if isinstance(fmt, dict)]
    if not formats:
        formats = [data]

    estimated_sizes: dict[str, int | None] = {}
    for option in available_qualities():
        estimated_sizes[option.value] = _estimate_size(
            data, formats, duration_seconds, option
        )

    return VideoInfo(
        title=title,
        thumbnail=thumbnail,
        duration_seconds=duration_seconds,
        uploader=uploader,
        site=site,
        estimated_sizes=estimated_sizes,
    )


def _parse_metadata_json(stdout: str) -> dict[str, Any]:
    text = stdout.strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Tolerate stray log lines around the JSON object.
        lines = [line for line in text.splitlines() if line.lstrip().startswith("{")]
        parsed = None
        for line in reversed(lines):
            try:
                parsed = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    if not isinstance(parsed, dict):
        raise ValueError("metadata is not an object")
    return parsed


def _clean_text(value: Any, max_length: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = "".join(
        char for char in value.strip() if ord(char) >= 32 and ord(char) != 127
    )
    if not cleaned:
        return None
    return cleaned[:max_length]


def _safe_thumbnail(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    url = value.strip()
    if not url or len(url) > 2048 or any(char.isspace() for char in url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    return url


def _parse_duration(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value <= 0 or value > 7 * 24 * 3600:
        return None
    return int(round(value))


def _format_size(fmt: dict[str, Any], duration: int | None) -> int | None:
    for key in ("filesize", "filesize_approx"):
        value = fmt.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(value)
    tbr = fmt.get("tbr")
    if not isinstance(tbr, (int, float)) or isinstance(tbr, bool) or tbr <= 0:
        vbr = fmt.get("vbr")
        abr = fmt.get("abr")
        total = 0.0
        for bitrate in (vbr, abr):
            if isinstance(bitrate, (int, float)) and not isinstance(bitrate, bool) and bitrate > 0:
                total += float(bitrate)
        tbr = total if total > 0 else None
    fmt_duration = fmt.get("duration")
    if isinstance(fmt_duration, (int, float)) and fmt_duration > 0:
        seconds = float(fmt_duration)
    elif duration:
        seconds = float(duration)
    else:
        seconds = None
    if tbr and seconds:
        return int(float(tbr) * 1000 / 8 * seconds)
    return None


def _format_height(fmt: dict[str, Any]) -> int:
    height = fmt.get("height")
    if isinstance(height, (int, float)) and not isinstance(height, bool) and height > 0:
        return int(height)
    return 0


def _has_video(fmt: dict[str, Any]) -> bool:
    return fmt.get("vcodec") != "none"


def _has_audio(fmt: dict[str, Any]) -> bool:
    return fmt.get("acodec") != "none"


def _is_combined(fmt: dict[str, Any]) -> bool:
    return _has_video(fmt) and _has_audio(fmt)


def _is_audio_only(fmt: dict[str, Any]) -> bool:
    return (not _has_video(fmt)) and _has_audio(fmt)


def _is_video_only(fmt: dict[str, Any]) -> bool:
    return _has_video(fmt) and (not _has_audio(fmt))


def _best_by_height(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda fmt: (
            _format_height(fmt),
            float(fmt.get("tbr") or 0),
            int(fmt.get("filesize") or fmt.get("filesize_approx") or 0),
        ),
    )


def _best_audio(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda fmt: (
            float(fmt.get("abr") or fmt.get("tbr") or 0),
            int(fmt.get("filesize") or fmt.get("filesize_approx") or 0),
        ),
    )


def _estimate_video(
    formats: list[dict[str, Any]], duration: int | None, height: int
) -> int | None:
    # Mirror _format_args: combined MP4 at the exact requested height first,
    # then a merged video+audio pair at the height ceiling, then combined
    # streams with a lower height.
    exact_mp4_combined = [
        fmt
        for fmt in formats
        if _is_combined(fmt)
        and str(fmt.get("ext") or "").lower() == "mp4"
        and _format_height(fmt) == height
    ]
    chosen = _best_by_height(exact_mp4_combined)
    if chosen is not None:
        return _format_size(chosen, duration)

    video = [
        fmt
        for fmt in formats
        if _is_video_only(fmt) and 0 < _format_height(fmt) <= height
    ]
    mp4_video = [fmt for fmt in video if str(fmt.get("ext") or "").lower() == "mp4"]
    video_choice = _best_by_height(mp4_video) or _best_by_height(video)

    audio = [fmt for fmt in formats if _is_audio_only(fmt)]
    m4a_audio = [fmt for fmt in audio if str(fmt.get("ext") or "").lower() == "m4a"]
    audio_choice = _best_audio(m4a_audio) or _best_audio(audio)

    if video_choice is not None and audio_choice is not None:
        video_size = _format_size(video_choice, duration)
        audio_size = _format_size(audio_choice, duration)
        if video_size is not None and audio_size is not None:
            return video_size + audio_size

    combined = [
        fmt
        for fmt in formats
        if _is_combined(fmt) and 0 < _format_height(fmt) <= height
    ]
    mp4_combined = [
        fmt for fmt in combined if str(fmt.get("ext") or "").lower() == "mp4"
    ]
    chosen = _best_by_height(mp4_combined) or _best_by_height(combined)
    if chosen is not None:
        return _format_size(chosen, duration)

    # Direct links and extractors without per-format height metadata.
    any_combined_mp4 = [
        fmt
        for fmt in formats
        if _is_combined(fmt) and str(fmt.get("ext") or "").lower() == "mp4"
    ]
    chosen = _best_by_height(any_combined_mp4) or _best_by_height(
        [fmt for fmt in formats if _is_combined(fmt)]
    )
    if chosen is not None:
        return _format_size(chosen, duration)
    return None


def _estimate_audio(formats: list[dict[str, Any]], duration: int | None) -> int | None:
    audio = [fmt for fmt in formats if _is_audio_only(fmt)]
    m4a_audio = [fmt for fmt in audio if str(fmt.get("ext") or "").lower() == "m4a"]
    chosen = _best_audio(m4a_audio) or _best_audio(audio)
    if chosen is not None:
        return _format_size(chosen, duration)

    # Only combined formats are available: estimate the extracted audio stream
    # from its audio bitrate rather than the full video file size.
    fallback = [fmt for fmt in formats if _has_audio(fmt)]
    chosen = _best_audio(fallback)
    if chosen is None:
        return None
    bitrate = chosen.get("abr") or chosen.get("tbr")
    if (
        isinstance(bitrate, (int, float))
        and not isinstance(bitrate, bool)
        and bitrate > 0
        and duration
    ):
        return int(float(bitrate) * 1000 / 8 * duration)
    return _format_size(chosen, duration)


def _estimate_size(
    data: dict[str, Any],
    formats: list[dict[str, Any]],
    duration: int | None,
    quality: Quality,
) -> int | None:
    if quality.value == "audio":
        estimate = _estimate_audio(formats, duration)
    else:
        estimate = _estimate_video(formats, duration, _effective_height(quality))
    if estimate is None:
        top_level = _format_size(data, duration)
        if top_level is not None:
            return top_level
    return estimate


def download_video(
    raw_url: str,
    downloads_root: Path,
    *,
    quality: Quality | str | None = None,
    timeout: float | None = None,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[DownloadProgress], None] | None = None,
) -> PreparedDownload:
    """Validate the URL and fetch the video into a fresh per-job directory."""
    try:
        url = validate_url(raw_url)
    except URLValidationError as exc:
        raise DownloadError(400, str(exc)) from exc

    if isinstance(quality, str) or quality is None:
        try:
            quality = resolve_quality(quality)
        except ValueError as exc:
            raise DownloadError(400, str(exc)) from exc

    downloads_root.mkdir(parents=True, exist_ok=True)
    job_dir = downloads_root / uuid.uuid4().hex
    job_dir.mkdir(mode=0o700)

    try:
        timeout_seconds = (
            float(settings.download_timeout_seconds) if timeout is None else float(timeout)
        )
        _run_ytdlp(
            url,
            job_dir,
            quality,
            timeout_seconds,
            cancel_event,
            progress_callback,
        )
        path = _find_downloaded_file(
            job_dir, preferred_ext=".m4a" if quality.value == "audio" else None
        )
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
    except BaseException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise


def _find_downloaded_file(
    job_dir: Path, *, preferred_ext: str | None = None
) -> Path:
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
    if preferred_ext:
        matching = [path for path in candidates if path.suffix.lower() == preferred_ext]
        if matching:
            candidates = matching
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
