"""URL validation so the server never feeds arbitrary input to yt-dlp.

Only public http(s) URLs are accepted. Loopback, private, link-local and
reserved hosts are rejected to reduce SSRF risk.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

MAX_URL_LENGTH = 2048

_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
}


class URLValidationError(ValueError):
    """Raised when a submitted URL is not acceptable."""


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global) and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_url(raw_url: str) -> str:
    """Return a cleaned URL or raise URLValidationError with a user-safe message."""
    if not isinstance(raw_url, str):
        raise URLValidationError("Please provide a URL as text.")

    url = raw_url.strip()
    if not url:
        raise URLValidationError("Paste a video link first.")
    if len(url) > MAX_URL_LENGTH:
        raise URLValidationError("That link is too long.")
    if any(char.isspace() for char in url) or "\\" in url:
        raise URLValidationError("That doesn't look like a valid link.")

    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise URLValidationError("That doesn't look like a valid link.") from exc

    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise URLValidationError("Only http:// and https:// links are supported.")
    if parts.username is not None or parts.password is not None:
        raise URLValidationError("Links with embedded credentials aren't supported.")

    hostname = parts.hostname
    if not hostname:
        raise URLValidationError("That link is missing a hostname.")

    try:
        port = parts.port
    except ValueError as exc:
        raise URLValidationError("That link has an invalid port.") from exc

    host = hostname.rstrip(".").lower()
    if (
        not host
        or host in _BLOCKED_HOSTNAMES
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        raise URLValidationError("That host isn't allowed.")

    # Literal IP address (v4 or v6, including IPv4-mapped IPv6).
    try:
        literal_ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if not _is_public_ip(literal_ip):
            raise URLValidationError("That host isn't allowed.")
        return url

    # Resolve the hostname and make sure every address is public.
    try:
        infos = socket.getaddrinfo(
            host,
            port or (443 if scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise URLValidationError("Couldn't find that website. Check the link and try again.") from exc

    addresses = {
        str(info[4][0]).split("%", 1)[0]
        for info in infos
        if info[4] and info[4][0]
    }
    if not addresses:
        raise URLValidationError("Couldn't find that website.")

    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as exc:
            raise URLValidationError("That host isn't allowed.") from exc
        if not _is_public_ip(ip):
            raise URLValidationError("That host isn't allowed.")

    return url
