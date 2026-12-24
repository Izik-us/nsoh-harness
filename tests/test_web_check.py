from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

import pytest

import nsoh.web.net as web_net
import nsoh.web.search as web_search
from nsoh.cli import cmd_web_check


@pytest.fixture
def local_web_server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/missing":
                self.send_response(404)
                self.end_headers()
                return
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/docs")
                self.end_headers()
                return
            if self.path == "/robots.txt":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"User-agent: *\nDisallow: /private\n")
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"documentation")

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _wire_local_endpoints(monkeypatch, base_url):
    from nsoh import cli

    monkeypatch.setattr(cli, "_WEB_CHECK_DOCS_URL", f"{base_url}/docs")
    monkeypatch.setattr(cli, "_WEB_CHECK_404_URL", f"{base_url}/missing")
    monkeypatch.setattr(cli, "_WEB_CHECK_REDIRECT_URL", f"{base_url}/redirect")
    monkeypatch.setattr(cli, "_WEB_CHECK_ROBOTS_URL", f"{base_url}/robots.txt")

    def local_fetch(url, policy):
        try:
            response = urlopen(url, timeout=2)
        except HTTPError as exc:
            response = exc
        except URLError as exc:
            raise OSError(str(exc)) from exc
        with response:
            body = response.read()
            return SimpleNamespace(
                url=response.geturl(),
                status=response.status,
                headers=dict(response.headers.items()),
                body=body,
                text=body.decode("utf-8", errors="replace"),
            )

    monkeypatch.setattr(web_net, "safe_fetch", local_fetch)


def test_web_check_reports_provider_and_fetch_results_with_timings(
    tmp_path, monkeypatch, capsys, local_web_server
):
    _wire_local_endpoints(monkeypatch, local_web_server)
    sources = []

    def search(query, source, *, config, k):
        sources.append(source)
        return [{"url": "https://results.example.com/", "title": "Result"}]

    monkeypatch.setattr(web_search, "search", search)
    with pytest.raises(SystemExit) as exc:
        cmd_web_check(SimpleNamespace(repo=tmp_path))

    output = capsys.readouterr().out
    expected_sources = [
        "auto",
        "web",
        "wikipedia",
        "arxiv",
        "pypi",
        "github",
        "stackoverflow",
    ]
    assert exc.value.code == 0
    assert sources == expected_sources
    assert output.count("PASS") == len(expected_sources) + 4
    assert "search source=auto" in output
    assert "docs page" in output
    assert "404" in output
    assert "redirect" in output
    assert "robots" in output
    assert all("s)" in line for line in output.splitlines())


def test_web_check_continues_after_failures_and_exits_nonzero(
    tmp_path, monkeypatch, capsys, local_web_server
):
    _wire_local_endpoints(monkeypatch, local_web_server)

    def search(query, source, *, config, k):
        if source == "arxiv":
            raise OSError("provider unavailable")
        return [{"url": "https://results.example.com/"}]

    monkeypatch.setattr(web_search, "search", search)
    with pytest.raises(SystemExit) as exc:
        cmd_web_check(SimpleNamespace(repo=tmp_path))

    output = capsys.readouterr().out
    assert exc.value.code == 1
    assert "[FAIL] search source=arxiv" in output
    assert "[PASS] docs page" in output
    assert "[PASS] robots" in output
