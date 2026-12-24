"""Pinned-IP HTTP transport for web requests."""

import codecs
import http.client
import ipaddress
import os
import random
import re
import socket
import threading
import time
import zlib
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    Request,
    build_opener,
)
from urllib.robotparser import RobotFileParser

from nsoh import __version__
from nsoh.web.policy import (
    HostRateLimiter,
    guard_exfiltration,
    is_safe_ip,
    normalize_url,
)

MAX_BODY_BYTES = 3 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 3 * 1024 * 1024
CONNECT_TIMEOUT = 8.0
TOTAL_TIMEOUT = 20.0
ROBOTS_TTL = 24 * 60 * 60
USER_AGENT = (
    f"nsoh/{__version__} (local coding agent; +https://github.com/Izik-us/nsoh-harness)"
)
_DEFAULT_RATE_LIMITER = HostRateLimiter()
_ROBOTS_CACHE: dict[tuple[str, str, int], tuple[float, str | None]] = {}
_ROBOTS_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class Fetched:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes

    @property
    def text(self) -> str:
        return _decode_body(self.body, self.headers)


def _resolved_addresses(host: str, port: int, resolver) -> list[str]:
    records = (resolver(host, port) if resolver is not None
               else socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
    addresses = []
    for record in records:
        if isinstance(record, str):
            addresses.append(record)
        elif isinstance(record, tuple) and len(record) >= 5:
            addresses.append(record[4][0])
        else:
            raise ValueError("resolver returned an invalid address record")
    if not addresses:
        raise ValueError("host resolved to no addresses")
    return list(dict.fromkeys(addresses))


def _address_refusal(address: str, allow_loopback: bool) -> str | None:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return "invalid"
    if parsed.is_loopback:
        return None if allow_loopback else "loopback"
    if not is_safe_ip(address):
        if parsed.is_link_local:
            return "link-local"
        if parsed.is_private:
            return "private"
        if parsed.is_multicast:
            return "multicast"
        return "non-public"
    return None


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, connect_ip: str, *, port: int | None = None, **kwargs):
        self._connect_ip = connect_ip
        super().__init__(host, port=port, **kwargs)

    def connect(self):
        self.sock = socket.create_connection(
            (self._connect_ip, self.port), self.timeout, self.source_address
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, connect_ip: str, *, port: int | None = None, **kwargs):
        self._connect_ip = connect_ip
        super().__init__(host, port=port, **kwargs)

    def connect(self):
        sock = socket.create_connection(
            (self._connect_ip, self.port), self.timeout, self.source_address
        )
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTPHandler(HTTPHandler):
    def __init__(self, connect_ip: str):
        super().__init__()
        self._connect_ip = connect_ip

    def http_open(self, request):
        def create(host, **kwargs):
            parsed = urlsplit("//" + host)
            return _PinnedHTTPConnection(
                parsed.hostname, self._connect_ip, port=parsed.port, **kwargs
            )

        return self.do_open(create, request)


class _PinnedHTTPSHandler(HTTPSHandler):
    def __init__(self, connect_ip: str):
        super().__init__()
        self._connect_ip = connect_ip

    def https_open(self, request):
        def create(host, **kwargs):
            parsed = urlsplit("//" + host)
            return _PinnedHTTPSConnection(
                parsed.hostname,
                self._connect_ip,
                port=parsed.port,
                context=self._context,
                **kwargs,
            )

        return self.do_open(create, request)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_RETRY_STATUSES = {429, 502, 503, 504}
_CHARSET = re.compile(r"\bcharset\s*=\s*[\"']?([^;\s\"']+)", re.IGNORECASE)
_META_CHARSET = re.compile(
    rb"<meta\b[^>]*?charset\s*=\s*[\"']?\s*([^\s\"'/>;]+)",
    re.IGNORECASE,
)


def _header_value(headers, name: str) -> str:
    return next(
        (str(value) for key, value in headers.items() if key.casefold() == name.casefold()),
        "",
    )


def _decode_body(body: bytes, headers) -> str:
    content_type = _header_value(headers, "Content-Type")
    match = _CHARSET.search(content_type)
    declared = [match.group(1)] if match else []
    meta = _META_CHARSET.search(body[:1024])
    if meta:
        declared.append(meta.group(1).decode("ascii", "ignore"))
    for charset in declared:
        try:
            codecs.lookup(charset)
            return body.decode(charset, errors="replace")
        except LookupError:
            continue
    for marker, charset in (
        (codecs.BOM_UTF32_BE, "utf-32"),
        (codecs.BOM_UTF32_LE, "utf-32"),
        (codecs.BOM_UTF8, "utf-8-sig"),
        (codecs.BOM_UTF16_BE, "utf-16"),
        (codecs.BOM_UTF16_LE, "utf-16"),
    ):
        if body.startswith(marker):
            return body.decode(charset, errors="replace")
    return body.decode("utf-8", errors="replace")


def _check_deadline(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("web request exceeded the 20 second total timeout")
    return remaining


def _set_read_timeout(response, timeout: float) -> None:
    raw = getattr(getattr(response, "fp", None), "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is not None:
        sock.settimeout(timeout)


def _inflate_chunk(decoder, chunk: bytes, output: bytearray, encoding: str):
    raw_deflate = False
    while chunk:
        try:
            piece = decoder.decompress(
                chunk, MAX_DECOMPRESSED_BYTES - len(output) + 1
            )
        except zlib.error as exc:
            if encoding == "deflate" and not raw_deflate:
                decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                raw_deflate = True
                continue
            raise ValueError("invalid compressed web response") from exc
        output.extend(piece)
        if len(output) > MAX_DECOMPRESSED_BYTES:
            raise ValueError("decompressed web response exceeds the 3 MB limit")
        chunk = decoder.unconsumed_tail
    return decoder


def _read_body(response, headers, deadline: float) -> bytes:
    encoding = _header_value(headers, "Content-Encoding").strip().casefold()
    decoder = None
    if encoding == "gzip":
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decoder = zlib.decompressobj()
    output = bytearray()
    received = 0
    while received < MAX_BODY_BYTES:
        remaining = _check_deadline(deadline)
        _set_read_timeout(response, remaining)
        chunk = response.read(min(65536, MAX_BODY_BYTES - received))
        if time.monotonic() > deadline:
            raise TimeoutError("web request exceeded the 20 second total timeout")
        if not chunk:
            break
        chunk = chunk[:MAX_BODY_BYTES - received]
        received += len(chunk)
        if decoder is None:
            output.extend(chunk)
        else:
            decoder = _inflate_chunk(decoder, chunk, output, encoding)
    if decoder is not None:
        try:
            output.extend(decoder.flush())
        except zlib.error as exc:
            raise ValueError("invalid compressed web response") from exc
        if len(output) > MAX_DECOMPRESSED_BYTES:
            raise ValueError("decompressed web response exceeds the 3 MB limit")
    return bytes(output)


def _retry_after_seconds(headers) -> float | None:
    value = headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, min(10.0, float(value)))
    except (TypeError, ValueError):
        try:
            timestamp = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        return max(0.0, min(10.0, timestamp.timestamp() - time.time()))


def _retryable_error(error: Exception) -> bool:
    if isinstance(error, URLError):
        error = error.reason
    return isinstance(
        error,
        (
            TimeoutError,
            socket.timeout,
            ConnectionResetError,
            ConnectionAbortedError,
            http.client.RemoteDisconnected,
        ),
    )


def _retry_delay(attempt: int, headers) -> float:
    backoff = min(10.0, 0.5 * (2 ** attempt) + random.uniform(0.0, 0.25))
    retry_after = _retry_after_seconds(headers)
    return min(10.0, max(backoff, retry_after or 0.0))


def _close_response(response) -> None:
    close = getattr(response, "close", None)
    if close is not None:
        close()


def _policy_value(policy, name: str, default):
    if isinstance(policy, dict):
        return policy.get(name, default)
    return getattr(policy, name, default)


def _robot_rule_matches(path: str, rule: str) -> bool:
    pattern = re.escape(rule).replace(r"\*", ".*")
    if not rule.endswith("$"):
        pattern += ".*"
    return re.match("^" + pattern, path) is not None


def _disallow_rule(text: str, url: str) -> str:
    parser = RobotFileParser()
    parser.parse(text.splitlines())
    parsed = urlsplit(url)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    entries = [entry for entry in parser.entries if entry.applies_to(USER_AGENT)]
    if not entries and parser.default_entry and parser.default_entry.applies_to(USER_AGENT):
        entries = [parser.default_entry]
    rules = [
        rule.path
        for entry in entries
        for rule in entry.rulelines
        if not rule.allowance and _robot_rule_matches(path, rule.path)
    ]
    if rules:
        return max(rules, key=len)
    return next(
        (value.strip() for line in text.splitlines()
         for field, separator, value in [line.partition(":")]
         if separator and field.strip().casefold() == "disallow" and value.strip()),
        "Disallow rule in robots.txt",
    )


def _check_robots(url: str, policy, resolver, opener, allow_loopback, deadline) -> None:
    parsed = urlsplit(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    key = (parsed.scheme, (parsed.hostname or "").casefold(), port)
    clock = _policy_value(policy, "clock", time.time)
    now = clock()
    with _ROBOTS_CACHE_LOCK:
        cached = _ROBOTS_CACHE.get(key)
    if cached is not None and now - cached[0] < ROBOTS_TTL:
        text = cached[1]
    else:
        robots_url = urlunsplit((parsed.scheme, parsed.netloc, "/robots.txt", "", ""))
        try:
            response = _fetch_url(
                robots_url,
                policy,
                resolver=resolver,
                opener=opener,
                allow_loopback=allow_loopback,
                deadline=deadline,
                respect_robots=False,
            )
        except (OSError, TimeoutError, URLError, http.client.HTTPException):
            text = None
        else:
            text = response.text if 200 <= response.status < 300 else None
        with _ROBOTS_CACHE_LOCK:
            _ROBOTS_CACHE[key] = (clock(), text)
    if text is None:
        return
    parser = RobotFileParser()
    parser.parse(text.splitlines())
    if not parser.can_fetch(USER_AGENT, url):
        raise ValueError(f"robots.txt Disallow rule: {_disallow_rule(text, url)}")


def _fetch_url(
    url: str,
    policy,
    *,
    resolver,
    opener,
    allow_loopback: bool,
    deadline: float,
    respect_robots: bool,
    request_headers: dict[str, str] | None = None,
    request_data: bytes | None = None,
    request_method: str = "GET",
) -> Fetched:
    current = normalize_url(url)
    redirects = 0
    while True:
        guard_exfiltration(current)
        parsed = urlsplit(current)
        if respect_robots and _policy_value(policy, "respect_robots", True):
            _check_robots(current, policy, resolver, opener, allow_loopback, deadline)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = _resolved_addresses(parsed.hostname, port, resolver)
        for address in addresses:
            reason = _address_refusal(address, allow_loopback)
            if reason:
                raise ValueError(f"refused resolved address ({reason})")
        transport = opener if opener is not None else build_opener(
            _PinnedHTTPHandler(addresses[0]),
            _PinnedHTTPSHandler(addresses[0]),
            _NoRedirect(),
        )
        rate_limiter = _policy_value(policy, "rate_limiter", None) or _DEFAULT_RATE_LIMITER
        attempts = 0
        while True:
            try:
                rate_limiter.wait(parsed.hostname)
                remaining = _check_deadline(deadline)
                response = transport.open(
                    Request(
                        current,
                        data=request_data,
                        headers={"User-Agent": USER_AGENT, **(request_headers or {})},
                        method=request_method,
                    ),
                    timeout=min(CONNECT_TIMEOUT, remaining),
                )
            except HTTPError as exc:
                response = exc
            except Exception as exc:
                if attempts < 2 and _retryable_error(exc):
                    time.sleep(_retry_delay(attempts, {}))
                    attempts += 1
                    continue
                raise
            status = response.getcode()
            headers = dict(response.headers.items())
            if status in _RETRY_STATUSES and attempts < 2:
                delay = _retry_delay(attempts, headers)
                _close_response(response)
                time.sleep(delay)
                attempts += 1
                continue
            if status in _REDIRECT_STATUSES and headers.get("Location"):
                body = b""
                break
            try:
                body = _read_body(response, headers, deadline)
            except TimeoutError:
                _close_response(response)
                if attempts < 2:
                    time.sleep(_retry_delay(attempts, {}))
                    attempts += 1
                    continue
                raise
            break
        if status in _REDIRECT_STATUSES and headers.get("Location"):
            if redirects >= 5:
                _close_response(response)
                raise ValueError("refused redirect chain longer than five hops")
            target = normalize_url(urljoin(current, headers["Location"]))
            if parsed.scheme == "https" and urlsplit(target).scheme == "http":
                _close_response(response)
                raise ValueError("refused https-to-http redirect downgrade")
            _close_response(response)
            current = target
            redirects += 1
            continue
        _close_response(response)
        if _header_value(headers, "Content-Encoding").strip():
            headers = {
                key: value
                for key, value in headers.items()
                if key.casefold() not in {"content-encoding", "content-length"}
            }
            headers["Content-Length"] = str(len(body))
        return Fetched(url=current, status=status, headers=headers, body=body)


def safe_fetch(
    url: str,
    policy,
    *,
    resolver=None,
    opener=None,
    allow_loopback: bool = False,
) -> Fetched:
    """Fetch one URL, revalidating and pinning every redirect hop."""
    request_method = _policy_value(policy, "method", "GET")
    request_data = _policy_value(policy, "data", None)
    if request_method not in {"GET", "POST"}:
        raise ValueError("web request method must be GET or POST")
    if isinstance(request_data, str):
        request_data = request_data.encode("utf-8")
    if request_data is not None and not isinstance(request_data, bytes):
        raise ValueError("web request data must be text or bytes")
    if request_method == "GET" and request_data is not None:
        raise ValueError("GET web requests cannot include a body")
    return _fetch_url(
        url,
        policy,
        resolver=resolver,
        opener=opener,
        allow_loopback=allow_loopback,
        deadline=time.monotonic() + TOTAL_TIMEOUT,
        respect_robots=True,
        request_data=request_data,
        request_method=request_method,
    )


def has_brave_api_key() -> bool:
    """Report key availability without exposing the key outside this module."""
    return bool(os.environ.get("NSOH_BRAVE_API_KEY"))


def brave_search_fetch(query: str, policy, *, resolver=None, opener=None) -> Fetched | None:
    """Perform a Brave Search API request without exposing its credential to callers."""
    key = os.environ.get("NSOH_BRAVE_API_KEY")
    if not key:
        return None
    url = "https://api.search.brave.com/res/v1/web/search?" + urlencode(
        {"q": query, "count": 8}
    )
    return _fetch_url(
        url,
        policy,
        resolver=resolver,
        opener=opener,
        allow_loopback=False,
        deadline=time.monotonic() + TOTAL_TIMEOUT,
        respect_robots=False,
        request_headers={"Accept": "application/json", "X-Subscription-Token": key},
    )
