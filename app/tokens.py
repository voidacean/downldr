"""Signed, stateless temporary download tokens.

Tokens are URL-safe and self-contained so a download started by one serverless
instance can be verified by any other instance without shared state.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any

TOKEN_MAX_LENGTH = 2048
_MAX_FILENAME_LENGTH = 512
_MAX_PATHNAME_LENGTH = 1024


class TokenError(ValueError):
    """The token is malformed or its signature is invalid."""


class TokenExpired(TokenError):
    """The token has a valid signature but is past its expiry."""

    def __init__(self, payload: "DownloadToken") -> None:
        super().__init__("That download link is invalid or has expired.")
        self.payload = payload


@dataclass(frozen=True)
class DownloadToken:
    pathname: str
    filename: str
    media_type: str
    size_bytes: int
    expires_at: int


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _has_control_char(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _signature(body: bytes, secret: bytes) -> str:
    digest = hmac.new(secret, body, hashlib.sha256).digest()
    return _b64encode(digest)


def sign_token(payload: DownloadToken, secret: bytes) -> str:
    """Encode and sign a download payload."""
    if not secret:
        raise ValueError("A signing secret is required.")
    raw = json.dumps(
        {
            "p": payload.pathname,
            "f": payload.filename,
            "m": payload.media_type,
            "s": payload.size_bytes,
            "e": payload.expires_at,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    body = _b64encode(raw)
    signature = _signature(body.encode("ascii"), secret)
    return f"{body}.{signature}"


def _decode_payload(data: Any) -> DownloadToken:
    if not isinstance(data, dict):
        raise TokenError("Invalid download token.")

    pathname = data.get("p")
    filename = data.get("f")
    media_type = data.get("m")
    size_bytes = data.get("s")
    expires_at = data.get("e")

    if (
        not isinstance(pathname, str)
        or not pathname
        or len(pathname) > _MAX_PATHNAME_LENGTH
        or _has_control_char(pathname)
    ):
        raise TokenError("Invalid download token.")
    if (
        not isinstance(filename, str)
        or not filename
        or len(filename) > _MAX_FILENAME_LENGTH
        or _has_control_char(filename)
    ):
        raise TokenError("Invalid download token.")
    if (
        not isinstance(media_type, str)
        or not media_type
        or len(media_type) > 128
        or _has_control_char(media_type)
    ):
        raise TokenError("Invalid download token.")
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 0:
        raise TokenError("Invalid download token.")
    if isinstance(expires_at, bool) or not isinstance(expires_at, int) or expires_at <= 0:
        raise TokenError("Invalid download token.")

    return DownloadToken(
        pathname=pathname,
        filename=filename,
        media_type=media_type,
        size_bytes=size_bytes,
        expires_at=expires_at,
    )


def verify_token(token: str, secret: bytes, *, now: float | None = None) -> DownloadToken:
    """Verify a token's signature and expiry, returning its payload."""
    if not secret:
        raise TokenError("Invalid download token.")
    if not isinstance(token, str) or not token or len(token) > TOKEN_MAX_LENGTH:
        raise TokenError("Invalid download token.")

    body, separator, signature = token.partition(".")
    if not separator or not body or not signature or "." in signature:
        raise TokenError("Invalid download token.")

    try:
        body_bytes = body.encode("ascii")
        signature_bytes = signature.encode("ascii")
    except UnicodeEncodeError as exc:
        raise TokenError("Invalid download token.") from exc

    expected = _signature(body_bytes, secret).encode("ascii")
    if not hmac.compare_digest(signature_bytes, expected):
        raise TokenError("Invalid download token.")

    try:
        decoded = _b64decode(body).decode("utf-8")
        data = json.loads(decoded)
    except (ValueError, UnicodeDecodeError) as exc:
        raise TokenError("Invalid download token.") from exc

    payload = _decode_payload(data)
    current_time = time.time() if now is None else now
    if payload.expires_at <= current_time:
        raise TokenExpired(payload)
    return payload
