"""Supported download qualities and their server-side limits."""

from __future__ import annotations

from dataclasses import dataclass

from .config import settings


class QualityError(ValueError):
    """Raised when a requested quality is not available."""


@dataclass(frozen=True)
class Quality:
    value: str
    label: str
    height: int | None  # None means audio-only


QUALITIES: tuple[Quality, ...] = (
    Quality("1080p", "1080p", 1080),
    Quality("720p", "720p", 720),
    Quality("480p", "480p", 480),
    Quality("audio", "Audio (M4A)", None),
)

DEFAULT_QUALITY = "720p"


def available_qualities(max_height: int | None = None) -> list[Quality]:
    limit = settings.max_height if max_height is None else max_height
    options = [q for q in QUALITIES if q.height is None or q.height <= limit]
    if not any(q.height is not None for q in options):
        # Keep at least the lowest video choice even if the configured limit is
        # unusually low; download_video still caps the actual height.
        options.insert(0, QUALITIES[-2])
    return options


def default_quality(options: list[Quality] | None = None) -> str:
    opts = options if options is not None else available_qualities()
    values = [q.value for q in opts]
    if DEFAULT_QUALITY in values:
        return DEFAULT_QUALITY
    for option in opts:
        if option.height is not None:
            return option.value
    return opts[0].value


def resolve_quality(raw: str | None) -> Quality:
    options = available_qualities()
    value = (raw or "").strip().lower()
    if not value:
        value = default_quality(options)
    for option in options:
        if option.value == value:
            return option
    if any(q.value == value for q in QUALITIES):
        raise QualityError(
            "That quality isn't available on this server. Choose a lower quality."
        )
    raise QualityError("Choose one of the available quality options.")


def quality_options_payload() -> list[dict[str, str]]:
    return [
        {"value": quality.value, "label": quality.label}
        for quality in available_qualities()
    ]
