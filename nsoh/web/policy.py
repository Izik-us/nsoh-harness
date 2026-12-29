"""Pure URL policy helpers for web access."""

import ipaddress
import os
import re
import threading
import time
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from nsoh.utilities.sensitive import is_sensitive_path
from nsoh.utilities.textio import read_json, write_json

WEB_OFF_MESSAGE = "web access is off: ask the human to run /web on"
_TRACKING_KEYS = {"fbclid", "gclid"}
_TOKEN_SHAPE = re.compile(
    r"ghp_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9]{20,}|"
    r"AKIA[A-Z0-9]{16}|"
    r"xox[abprs]-[A-Za-z0-9-]{10,}|"
    r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{8,}|"
    r"-----BEGIN"
)


def display_host(host: str) -> str:
    """Return IDN hosts with their Unicode and ASCII forms."""
    if ":" in host:
        return host
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
        unicode_host = ascii_host.encode("ascii").decode("idna")
    except UnicodeError as exc:
        raise ValueError(f"invalid internationalized host: {host}") from exc
    if unicode_host.casefold() == ascii_host.casefold():
        return ascii_host
    return f"{unicode_host} ({ascii_host})"


def _ascii_hostname(host: str) -> str:
    if ":" in host:
        try:
            return f"[{ipaddress.IPv6Address(host).compressed}]"
        except ipaddress.AddressValueError as exc:
            raise ValueError(f"invalid URL host: {host}") from exc
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError(f"invalid internationalized host: {display_host(host)}") from exc


def normalize_url(url: str) -> str:
    """Validate and normalize a web URL, removing fragments and tracking parameters."""
    if not isinstance(url, str):
        raise TypeError("URL must be a string")
    if len(url) > 2000:
        raise ValueError("URL exceeds the 2000 character limit")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ValueError(f"invalid URL: {exc}") from exc
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"unsupported URL scheme: {parsed.scheme or '(missing)'}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL userinfo is not allowed")
    if not parsed.hostname:
        raise ValueError("URL must include a host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid URL port: {exc}") from exc
    host = _ascii_hostname(parsed.hostname)
    netloc = f"{host}:{port}" if port is not None else host
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not (key.casefold().startswith(("utm_", "mc_")) or key.casefold() in _TRACKING_KEYS)
    ]
    return urlunsplit((scheme, netloc, parsed.path, urlencode(query), ""))


def _contains_read_text(url: str, read_texts: list[str]) -> bool:
    candidates = (url, unquote(url))
    runs = {
        candidate[index:index + 48]
        for candidate in candidates
        for index in range(max(0, len(candidate) - 47))
    }
    return any(
        text[index:index + 48] in runs
        for text in read_texts
        if isinstance(text, str)
        for index in range(max(0, len(text) - 47))
    )


def _has_sensitive_path(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    paths = [unquote(parsed.path)]
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        paths.extend((unquote(key), unquote(value)))
    return any(is_sensitive_path(path) for path in paths)


def guard_exfiltration(url: str, *, read_texts: list[str] | None = None) -> None:
    """Reject URLs that expose local secrets, credentials, or copied file content."""
    candidate = unquote(url)
    for name, value in os.environ.items():
        if (value and len(value) >= 8
                and any(part in name.upper() for part in ("KEY", "TOKEN", "SECRET", "PASSWORD"))
                and value in candidate):
            raise ValueError("URL refused by exfiltration guard: environment secret")
    if _TOKEN_SHAPE.search(candidate):
        raise ValueError("URL refused by exfiltration guard: common token shape")
    if _has_sensitive_path(candidate):
        raise ValueError("URL refused by exfiltration guard: sensitive path")
    if _contains_read_text(url, read_texts or []):
        raise ValueError("URL refused by exfiltration guard: verbatim previously read text")


def web_access_enabled(config) -> bool:
    """Read the repository-keyed web switch from the user config directory."""
    path = getattr(config, "web_access_path", None)
    if path is None:
        return False
    state = read_json(path, {})
    return isinstance(state, dict) and state.get("enabled") is True


def set_web_access_enabled(config, enabled: bool) -> None:
    """Persist the web switch outside the repository."""
    if not isinstance(enabled, bool):
        raise TypeError("enabled must be a bool")
    path = getattr(config, "web_access_path", None)
    if path is None:
        raise ValueError("configuration has no user-level web access path")
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, {"enabled": enabled}, indent=2)


def _ambiguous_ip_literal(host: str) -> bool:
    if re.fullmatch(r"[0-9]+", host):
        return True
    parts = host.split(".")
    if not 2 <= len(parts) <= 4:
        return False
    numeric = all(re.fullmatch(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)", part) for part in parts)
    return numeric and any(
        part.lower().startswith("0x") or (len(part) > 1 and part.startswith("0"))
        for part in parts
    )


def is_safe_ip(address: str) -> bool:
    """Return whether an IP literal is globally routable and not a tunnel form."""
    if not isinstance(address, str):
        return False
    host = address[1:-1] if address.startswith("[") and address.endswith("]") else address
    if _ambiguous_ip_literal(host):
        return False
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError:
        return False
    if (
        isinstance(parsed, ipaddress.IPv6Address)
        and (parsed.ipv4_mapped is not None or parsed.sixtofour is not None or parsed.teredo is not None)
    ):
        return False
    return (parsed.is_global and not parsed.is_private and not parsed.is_loopback
            and not parsed.is_link_local and not parsed.is_multicast
            and not parsed.is_reserved and not parsed.is_unspecified)


def host_matches(host: str, suffix: str) -> bool:
    """Match a host itself or a dot-delimited subdomain of a configured suffix."""
    host = host.strip().rstrip(".")
    suffix = suffix.strip().removeprefix("*.").rstrip(".")
    if not host or not suffix:
        return False
    try:
        normalized_host = _ascii_hostname(host)
        normalized_suffix = _ascii_hostname(suffix)
    except ValueError:
        return False
    return normalized_host == normalized_suffix or normalized_host.endswith("." + normalized_suffix)


class HostRateLimiter:
    """Enforce a one-second minimum interval independently for each host."""

    def __init__(self, *, clock=time.monotonic, sleep=time.sleep):
        self._clock = clock
        self._sleep = sleep
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, host: str) -> None:
        try:
            key = _ascii_hostname(host.strip().rstrip("."))
        except ValueError:
            key = host.casefold()
        with self._lock:
            now = self._clock()
            due = max(now, self._last.get(key, now))
            self._last[key] = due + 1.0
        delay = due - now
        if delay > 0:
            self._sleep(delay)
