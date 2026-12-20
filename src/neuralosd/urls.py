"""URL validation for network boundaries.

urllib's default opener accepts non-HTTP schemes (notably ``file://``). A URL
that reached a network call from a CLI flag, source definition, provider
config or plugin must be an http(s) URL with a host and no embedded
credentials unless explicitly allowed. Localhost/private-network hosts remain
allowed (Ollama, Synapse gateways and self-hosted APIs are first-class).
"""
from __future__ import annotations

from urllib.parse import urlparse, quote


def require_http_url(url, what: str = "URL", *,
                     allow_credentials: bool = False) -> str:
    if not isinstance(url, str):
        raise ValueError(f"{what} must be a string")
    u = url.strip()
    if not u or any(ch in u for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"{what} is empty or contains control characters")
    try:
        p = urlparse(u)
    except ValueError as exc:
        raise ValueError(f"{what} is not a valid URL: {exc}")
    if p.scheme.lower() not in ("http", "https"):
        raise ValueError(f"{what} must use http:// or https:// "
                         f"(got scheme {p.scheme or 'none'!r})")
    if not p.hostname:
        raise ValueError(f"{what} must include a host")
    if p.username or p.password:
        if not allow_credentials:
            raise ValueError(f"{what} must not embed credentials; pass a "
                             "secret reference/token separately")
    try:
        _ = p.port
    except ValueError:
        raise ValueError(f"{what} has an invalid port")
    return u


def quote_path_value(value) -> str:
    """Percent-encode one value substituted into a URL path template."""
    return quote(str(value), safe="")
