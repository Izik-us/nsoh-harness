import gzip
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError

import pytest

from nsoh import __version__
from nsoh.web import net as web_net
from nsoh.web.net import Fetched, safe_fetch
from nsoh.web.policy import HostRateLimiter

NO_ROBOTS = {"respect_robots": False}


class FakeResponse:
    def __init__(self, status, headers=None, body=b"ok"):
        self.status = status
        self.headers = headers or {}
        self.body = body
        self.offset = 0
        self.read_sizes = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def getcode(self):
        return self.status

    def read(self, size=-1):
        self.read_sizes.append(size)
        if size < 0:
            size = len(self.body) - self.offset
        chunk = self.body[self.offset:self.offset + size]
        self.offset += len(chunk)
        return chunk


@pytest.fixture(autouse=True)
def disable_default_rate_wait(monkeypatch):
    limiter = getattr(web_net, "_DEFAULT_RATE_LIMITER", None)
    if limiter is not None:
        monkeypatch.setattr(limiter, "wait", lambda host: None)


class ScriptedOpener:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request.full_url, timeout))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def local_server():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get("Host"), self.headers.get("User-Agent")))
            if self.path == "/robots.txt":
                if (self.headers.get("Host") or "").startswith("blocked-robots.test"):
                    body = b"User-agent: *\nDisallow: /private"
                else:
                    body = b"User-agent: *\nDisallow:"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/redirect/"):
                number = int(self.path.rsplit("/", 1)[1])
                if number < 5:
                    self.send_response(302)
                    self.send_header("Location", f"/redirect/{number + 1}")
                    self.end_headers()
                    return
            elif self.path.startswith("/too-many/"):
                number = int(self.path.rsplit("/", 1)[1])
                self.send_response(302)
                self.send_header("Location", f"/too-many/{number + 1}")
                self.end_headers()
                return
            elif self.path == "/redirect-private":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()
                return
            body = b"local response"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, seen
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_safe_fetch_refuses_loopback_by_default(local_server):
    port, _ = local_server
    with pytest.raises(ValueError, match="loopback"):
        safe_fetch(f"http://127.0.0.1:{port}/", NO_ROBOTS)


def test_safe_fetch_pins_validated_ip_and_preserves_host_header(local_server):
    port, seen = local_server
    calls = []

    def resolver(host, resolved_port):
        calls.append((host, resolved_port))
        return ["127.0.0.1"]

    fetched = safe_fetch(
        f"http://example.test:{port}/resource",
        NO_ROBOTS,
        resolver=resolver,
        allow_loopback=True,
    )

    assert fetched.status == 200
    assert fetched.body == b"local response"
    assert seen == [
        (
            "/resource",
            f"example.test:{port}",
            f"nsoh/{__version__} (local coding agent; +https://github.com/Izik-us/nsoh-harness)",
        )
    ]
    assert calls == [("example.test", port)]


def test_safe_fetch_rejects_all_addresses_when_any_resolution_is_private(local_server):
    port, _ = local_server
    calls = []

    def resolver(host, resolved_port):
        calls.append((host, resolved_port))
        return ["93.184.216.34", "10.0.0.5"]

    with pytest.raises(ValueError, match="private"):
        safe_fetch(f"http://example.test:{port}/", NO_ROBOTS, resolver=resolver)
    assert calls == [("example.test", port)]


def test_safe_fetch_allows_five_redirect_hops(local_server):
    port, seen = local_server
    fetched = safe_fetch(
        f"http://example.test:{port}/redirect/0",
        NO_ROBOTS,
        resolver=lambda host, resolved_port: ["127.0.0.1"],
        allow_loopback=True,
    )
    assert fetched.status == 200
    assert len(seen) == 6


def test_safe_fetch_refuses_more_than_five_redirect_hops(local_server):
    port, seen = local_server
    with pytest.raises(ValueError, match="redirect"):
        safe_fetch(
            f"http://example.test:{port}/too-many/0",
            NO_ROBOTS,
            resolver=lambda host, resolved_port: ["127.0.0.1"],
            allow_loopback=True,
        )
    assert len(seen) == 6


def test_safe_fetch_revalidates_each_redirect_target(local_server):
    port, seen = local_server
    resolved = []

    def resolver(host, resolved_port):
        resolved.append(host)
        return [host if host == "169.254.169.254" else "127.0.0.1"]

    with pytest.raises(ValueError, match="link-local"):
        safe_fetch(
            f"http://example.test:{port}/redirect-private",
            NO_ROBOTS,
            resolver=resolver,
            allow_loopback=True,
        )
    assert resolved == ["example.test", "169.254.169.254"]
    assert len(seen) == 1


def test_safe_fetch_refuses_https_to_http_downgrade(monkeypatch):
    opener = ScriptedOpener([FakeResponse(302, {"Location": "http://other.test/path"})])
    with pytest.raises(ValueError, match="downgrade"):
        safe_fetch(
            "https://example.test/start",
            NO_ROBOTS,
            resolver=lambda host, port: ["93.184.216.34"],
            opener=opener,
        )
    assert len(opener.calls) == 1


@pytest.mark.parametrize("failure", [TimeoutError("timeout"), ConnectionResetError("reset")])
def test_safe_fetch_retries_timeouts_and_connection_resets(monkeypatch, failure):
    delays = []
    monkeypatch.setattr("time.sleep", delays.append)
    monkeypatch.setattr("random.uniform", lambda low, high: 0.0)
    opener = ScriptedOpener([failure, failure, FakeResponse(200)])
    fetched = safe_fetch(
        "https://example.test/path",
        NO_ROBOTS,
        resolver=lambda host, port: ["93.184.216.34"],
        opener=opener,
    )
    assert fetched.status == 200
    assert len(opener.calls) == 3
    assert delays == [0.5, 1.0]


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_safe_fetch_retries_transient_statuses(status, monkeypatch):
    delays = []
    monkeypatch.setattr("time.sleep", delays.append)
    monkeypatch.setattr("random.uniform", lambda low, high: 0.0)
    opener = ScriptedOpener([FakeResponse(status), FakeResponse(200)])
    fetched = safe_fetch(
        "https://example.test/path",
        NO_ROBOTS,
        resolver=lambda host, port: ["93.184.216.34"],
        opener=opener,
    )
    assert fetched.status == 200
    assert len(opener.calls) == 2
    assert len(delays) == 1


def test_safe_fetch_honors_retry_after_capped_at_ten_seconds(monkeypatch):
    delays = []
    monkeypatch.setattr("time.sleep", delays.append)
    monkeypatch.setattr("random.uniform", lambda low, high: 0.0)
    opener = ScriptedOpener([
        FakeResponse(429, {"Retry-After": "30"}),
        FakeResponse(200),
    ])
    safe_fetch(
        "https://example.test/path",
        NO_ROBOTS,
        resolver=lambda host, port: ["93.184.216.34"],
        opener=opener,
    )
    assert delays == [10.0]


@pytest.mark.parametrize("status", [403, 404])
def test_safe_fetch_never_retries_other_client_errors(status, monkeypatch):
    delays = []
    monkeypatch.setattr("time.sleep", delays.append)
    opener = ScriptedOpener([FakeResponse(status), FakeResponse(200)])
    fetched = safe_fetch(
        "https://example.test/path",
        NO_ROBOTS,
        resolver=lambda host, port: ["93.184.216.34"],
        opener=opener,
    )
    assert fetched.status == status
    assert len(opener.calls) == 1
    assert delays == []


def test_safe_fetch_performs_at_most_two_retries(monkeypatch):
    delays = []
    monkeypatch.setattr("time.sleep", delays.append)
    monkeypatch.setattr("random.uniform", lambda low, high: 0.0)
    opener = ScriptedOpener([FakeResponse(503), FakeResponse(503), FakeResponse(503)])
    fetched = safe_fetch(
        "https://example.test/path",
        NO_ROBOTS,
        resolver=lambda host, port: ["93.184.216.34"],
        opener=opener,
    )
    assert fetched.status == 503
    assert len(opener.calls) == 3
    assert delays == [0.5, 1.0]


def test_safe_fetch_uses_eight_second_connect_timeout():
    opener = ScriptedOpener([FakeResponse(200)])
    safe_fetch(
        "https://example.test/path",
        NO_ROBOTS,
        resolver=lambda host, port: ["93.184.216.34"],
        opener=opener,
    )
    assert opener.calls[0][1] == 8


def test_safe_fetch_enforces_twenty_second_total_timeout(monkeypatch):
    now = [0.0]

    class SlowResponse(FakeResponse):
        def read(self, size=-1):
            now[0] = 21.0
            return b"late"

    monkeypatch.setattr("time.monotonic", lambda: now[0])
    opener = ScriptedOpener([SlowResponse(200)])
    with pytest.raises(TimeoutError, match="20 second"):
        safe_fetch(
            "https://example.test/path",
            NO_ROBOTS,
            resolver=lambda host, port: ["93.184.216.34"],
            opener=opener,
        )


def test_safe_fetch_cuts_response_body_at_three_megabytes():
    response = FakeResponse(200, body=b"x" * (3 * 1024 * 1024 + 128))
    fetched = safe_fetch(
        "https://example.test/path",
        NO_ROBOTS,
        resolver=lambda host, port: ["93.184.216.34"],
        opener=ScriptedOpener([response]),
    )
    assert len(fetched.body) == 3 * 1024 * 1024
    assert sum(response.read_sizes) == 3 * 1024 * 1024


@pytest.mark.parametrize(
    ("encoding", "body", "expected"),
    [
        ("gzip", gzip.compress(b"compressed gzip"), b"compressed gzip"),
        ("deflate", zlib.compress(b"compressed deflate"), b"compressed deflate"),
    ],
)
def test_safe_fetch_decompresses_supported_encodings(encoding, body, expected):
    fetched = safe_fetch(
        "https://example.test/path",
        NO_ROBOTS,
        resolver=lambda host, port: ["93.184.216.34"],
        opener=ScriptedOpener([FakeResponse(200, {"Content-Encoding": encoding}, body)]),
    )
    assert fetched.body == expected
    assert "Content-Encoding" not in fetched.headers


def test_safe_fetch_refuses_decompression_bombs():
    body = gzip.compress(b"x" * (3 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match="decompressed"):
        safe_fetch(
            "https://example.test/path",
            NO_ROBOTS,
            resolver=lambda host, port: ["93.184.216.34"],
            opener=ScriptedOpener([FakeResponse(200, {"Content-Encoding": "gzip"}, body)]),
        )


def test_fetched_text_prefers_header_charset():
    fetched = Fetched(
        "https://example.test/",
        200,
        {"Content-Type": "text/html; charset=iso-8859-1"},
        b'<meta charset="utf-8">caf\xe9',
    )
    assert fetched.text == '<meta charset="utf-8">café'


def test_fetched_text_uses_meta_charset_when_header_has_none():
    fetched = Fetched(
        "https://example.test/",
        200,
        {"Content-Type": "text/html"},
        b'<meta charset="windows-1252">caf\xe9',
    )
    assert fetched.text == '<meta charset="windows-1252">café'


def test_fetched_text_uses_bom_when_header_and_meta_are_absent():
    fetched = Fetched("https://example.test/", 200, NO_ROBOTS, b"\xef\xbb\xbfhello")
    assert fetched.text == "hello"


def test_fetched_text_falls_back_to_utf8_with_replacement():
    fetched = Fetched("https://example.test/", 200, NO_ROBOTS, b"hello \xff")
    assert fetched.text == "hello \ufffd"


def test_fetched_text_skips_unrecognized_wrong_charset():
    fetched = Fetched(
        "https://example.test/",
        200,
        {"Content-Type": "text/html; charset=not-a-real-charset"},
        b'<meta charset="utf-8">caf\xc3\xa9',
    )
    assert fetched.text == '<meta charset="utf-8">café'


def test_safe_fetch_sends_required_user_agent(local_server):
    port, seen = local_server
    safe_fetch(
        f"http://example.test:{port}/user-agent",
        {"respect_robots": False},
        resolver=lambda host, resolved_port: ["127.0.0.1"],
        allow_loopback=True,
    )
    assert seen[0][2] == (
        f"nsoh/{__version__} (local coding agent; +https://github.com/Izik-us/nsoh-harness)"
    )


def test_safe_fetch_uses_policy_rate_limiter_between_same_host_requests(monkeypatch):
    now = [0.0]
    delays = []

    def sleep(seconds):
        delays.append(seconds)
        now[0] += seconds

    limiter = HostRateLimiter(clock=lambda: now[0], sleep=sleep)
    policy = {"respect_robots": False, "rate_limiter": limiter}
    opener = ScriptedOpener([FakeResponse(200), FakeResponse(200)])
    for path in ("/first", "/second"):
        safe_fetch(
            f"https://example.test{path}",
            policy,
            resolver=lambda host, port: ["93.184.216.34"],
            opener=opener,
        )
    assert delays == [1.0]


def test_safe_fetch_obeys_and_caches_robots_rules_for_twenty_four_hours(local_server):
    port, seen = local_server
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    limiter = HostRateLimiter(clock=lambda: now[0], sleep=sleep)
    policy = {
        "respect_robots": True,
        "rate_limiter": limiter,
        "clock": lambda: now[0],
    }

    for path in ("/first", "/second"):
        safe_fetch(
            f"http://cached-robots.test:{port}{path}",
            policy,
            resolver=lambda host, resolved_port: ["127.0.0.1"],
            allow_loopback=True,
        )
    assert [entry[0] for entry in seen].count("/robots.txt") == 1

    now[0] += 86401
    safe_fetch(
        f"http://cached-robots.test:{port}/third",
        policy,
        resolver=lambda host, resolved_port: ["127.0.0.1"],
        allow_loopback=True,
    )
    assert [entry[0] for entry in seen].count("/robots.txt") == 2


def test_safe_fetch_names_disallow_rule_and_skips_blocked_page(local_server):
    port, seen = local_server
    now = [0.0]
    limiter = HostRateLimiter(clock=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay))
    with pytest.raises(ValueError, match="Disallow.*\\/private"):
        safe_fetch(
            f"http://blocked-robots.test:{port}/private/data",
            {"respect_robots": True, "rate_limiter": limiter},
            resolver=lambda host, resolved_port: ["127.0.0.1"],
            allow_loopback=True,
        )
    assert [entry[0] for entry in seen] == ["/robots.txt"]


def test_safe_fetch_fails_open_when_robots_cannot_be_fetched():
    opener = ScriptedOpener([URLError("offline"), FakeResponse(200)])
    fetched = safe_fetch(
        "https://offline-robots.test/path",
        {"respect_robots": True},
        resolver=lambda host, port: ["93.184.216.34"],
        opener=opener,
    )
    assert fetched.status == 200
    assert len(opener.calls) == 2
