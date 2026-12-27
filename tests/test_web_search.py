import json
from pathlib import Path
from typing import ClassVar

from nsoh.web.net import Fetched, brave_search_fetch, safe_fetch
from nsoh.web.search import _search_searx, search


def _fetched(payload, url="https://search.example.test/search"):
    return Fetched(
        url,
        200,
        {"Content-Type": "application/json"},
        json.dumps(payload).encode(),
    )


def test_auto_search_tries_configured_searx_before_brave(monkeypatch):
    monkeypatch.setenv("NSOH_BRAVE_API_KEY", "never-log-this-key")
    calls = []

    def fetch(url, policy):
        calls.append(("searx", url))
        return _fetched({"results": []}, url)

    def brave(query, policy):
        calls.append(("brave", query))
        return _fetched(
            {"web": {"results": [{"title": "Brave result", "url": "https://docs.test/", "description": "docs"}]}}
        )

    results = search(
        "python docs",
        source="auto",
        config={"web_searx_url": "https://searx.example.test/search"},
        fetcher=fetch,
        brave_fetcher=brave,
    )
    assert [call[0] for call in calls] == ["searx", "brave"]
    assert results == [
        {
            "title": "Brave result",
            "url": "https://docs.test/",
            "snippet": "docs",
            "provider": "Brave Search",
        }
    ]


def test_searx_results_stop_provider_fallthrough_and_name_provider():
    calls = []

    def fetch(url, policy):
        calls.append(url)
        return _fetched(
            {"results": [{"title": "Local result", "url": "https://local.test/", "content": "local"}]},
            url,
        )

    def brave(query, policy):
        raise AssertionError("Brave should not be called after SearXNG returns results")

    results = search(
        "query",
        source="web",
        config={"web_searx_url": "https://searx.example.test/search"},
        fetcher=fetch,
        brave_fetcher=brave,
    )
    assert len(calls) == 1
    assert results[0]["provider"] == "SearXNG"
    assert results[0]["title"] == "Local result"


def test_searx_provider_is_skipped_when_not_configured():
    calls = []

    def fetch(url, policy):
        calls.append(url)
        raise AssertionError("SearXNG has no configured URL")

    def brave(query, policy):
        return None

    try:
        search("query", config={}, fetcher=fetch, brave_fetcher=brave)
    except ValueError as exc:
        assert "provider" in str(exc).casefold()
    else:
        raise AssertionError("search without providers must not succeed")
    assert calls == ["https://html.duckduckgo.com/html/"]


def test_brave_provider_is_skipped_when_no_api_key_is_available(monkeypatch):
    monkeypatch.delenv("NSOH_BRAVE_API_KEY", raising=False)
    calls = []

    def fetch(url, policy):
        calls.append(url)
        return _fetched({"results": []}, url)

    def brave(query, policy):
        return None

    try:
        search(
            "query",
            config={"web_searx_url": "https://searx.example.test/search"},
            fetcher=fetch,
            brave_fetcher=brave,
        )
    except ValueError:
        pass
    else:
        raise AssertionError("empty provider chain must not return success")
    assert calls == [
        "https://searx.example.test/search?q=query&format=json",
        "https://html.duckduckgo.com/html/",
    ]


def test_brave_key_is_sent_only_as_header_and_never_returned(monkeypatch):
    key = "test-brave-secret-key"
    monkeypatch.setenv("NSOH_BRAVE_API_KEY", key)

    class Response:
        headers: ClassVar[dict[str, str]] = {"Content-Type": "application/json"}

        def getcode(self):
            return 200

        def read(self, size=-1):
            return b'{"web":{"results":[]}}'

        def close(self):
            pass

    class Opener:
        def __init__(self):
            self.request = None

        def open(self, request, timeout):
            self.request = request
            return Response()

    opener = Opener()
    result = brave_search_fetch(
        "query",
        {"respect_robots": False},
        resolver=lambda host, port: ["93.184.216.34"],
        opener=opener,
    )
    assert opener.request.get_header("X-subscription-token") == key
    assert key not in result.text
    assert key not in repr(result)


def test_duckduckgo_html_fallback_posts_and_parses_saved_results(monkeypatch):
    monkeypatch.delenv("NSOH_BRAVE_API_KEY", raising=False)
    fixture = Path(__file__).parent / "fixtures" / "web" / "ddg_results.html"
    html = fixture.read_text(encoding="utf-8")
    calls = []

    class Response:
        text = html

    def fetch(url, policy):
        calls.append((url, policy))
        return Response()

    results = search("python docs", config={}, fetcher=fetch)

    assert len(calls) == 1
    url, policy = calls[0]
    assert url == "https://html.duckduckgo.com/html/"
    assert policy["method"] == "POST"
    assert policy["data"] == "q=python+docs"
    assert results == [
        {
            "title": "Python documentation",
            "url": "https://docs.python.org/3/",
            "snippet": "Official documentation for Python.",
            "provider": "DuckDuckGo",
        },
        {
            "title": "Example guide",
            "url": "https://www.example.test/guide",
            "snippet": "A practical guide to the topic.",
            "provider": "DuckDuckGo",
        },
    ]


def _specialized_fixture_fetcher(filename):
    content = (Path(__file__).parent / "fixtures" / "web" / filename).read_text(encoding="utf-8")
    calls = []

    class Response:
        text = content

    def fetch(url, policy):
        calls.append(url)
        return Response()

    return fetch, calls


def test_wikipedia_search_parses_saved_api_response():
    fetch, calls = _specialized_fixture_fetcher("wikipedia_search.json")
    results = search("python", source="wikipedia", fetcher=fetch)
    assert calls[0].startswith("https://en.wikipedia.org/w/api.php?")
    assert results == [
        {
            "title": "Python (programming language)",
            "url": "https://en.wikipedia.org/?curid=23862",
            "snippet": "A high-level programming language.",
            "provider": "Wikipedia",
        }
    ]


def test_arxiv_search_parses_saved_atom_feed():
    fetch, calls = _specialized_fixture_fetcher("arxiv_feed.xml")
    results = search("attention", source="arxiv", fetcher=fetch)
    assert calls[0].startswith("https://export.arxiv.org/api/query?")
    assert results == [
        {
            "title": "Attention Is All You Need",
            "url": "http://arxiv.org/abs/1706.03762v7",
            "snippet": "We propose a new simple network architecture.",
            "provider": "arXiv",
        }
    ]


def test_pypi_search_parses_saved_package_response():
    fetch, calls = _specialized_fixture_fetcher("pypi_package.json")
    results = search("requests", source="pypi", fetcher=fetch)
    assert calls == ["https://pypi.org/pypi/requests/json"]
    assert results == [
        {
            "title": "requests",
            "url": "https://requests.readthedocs.io/",
            "snippet": "Python HTTP for Humans.",
            "provider": "PyPI",
        }
    ]


def test_github_search_parses_saved_repository_response():
    fetch, calls = _specialized_fixture_fetcher("github_search.json")
    results = search("requests", source="github", fetcher=fetch)
    assert calls[0].startswith("https://api.github.com/search/repositories?")
    assert results == [
        {
            "title": "psf/requests",
            "url": "https://github.com/psf/requests",
            "snippet": "A simple, yet elegant, HTTP library.",
            "provider": "GitHub",
        }
    ]


def test_stackexchange_search_parses_saved_api_response():
    fetch, calls = _specialized_fixture_fetcher("stackexchange_search.json")
    results = search("python", source="stackexchange", fetcher=fetch)
    assert calls[0].startswith("https://api.stackexchange.com/2.3/search/advanced?")
    assert results == [
        {
            "title": "How do I make a request in Python?",
            "url": "https://stackoverflow.com/questions/123/example",
            "snippet": "Use a client library to make the request.",
            "provider": "StackExchange",
        }
    ]


def test_duckduckgo_captcha_is_reported_after_falling_through_prior_providers(monkeypatch):
    monkeypatch.setenv("NSOH_BRAVE_API_KEY", "configured")
    fixture = Path(__file__).parent / "fixtures" / "web" / "ddg_captcha.html"
    html = fixture.read_text(encoding="utf-8")
    calls = []

    class Response:
        text = html

    def fetch(url, policy):
        calls.append(("fetch", url))
        if "searx.example.test" in url:
            return _fetched({"results": []}, url)
        return Response()

    def brave(query, policy):
        calls.append(("brave", query))

    try:
        search(
            "python",
            config={"web_searx_url": "https://searx.example.test/search"},
            fetcher=fetch,
            brave_fetcher=brave,
        )
    except ValueError as exc:
        assert "provider DuckDuckGo layout changed or blocked" in str(exc)
    else:
        raise AssertionError("captcha response must not be treated as an empty result")
    assert calls == [
        ("fetch", "https://searx.example.test/search?q=python&format=json"),
        ("brave", "python"),
        ("fetch", "https://html.duckduckgo.com/html/"),
    ]


def test_duckduckgo_changed_layout_is_reported_after_fallback(monkeypatch):
    monkeypatch.delenv("NSOH_BRAVE_API_KEY", raising=False)
    fixture = Path(__file__).parent / "fixtures" / "web" / "ddg_changed_layout.html"
    html = fixture.read_text(encoding="utf-8")

    class Response:
        text = html

    def fetch(url, policy):
        if "searx.example.test" in url:
            return _fetched({"results": []}, url)
        return Response()

    try:
        search(
            "python",
            config={"web_searx_url": "https://searx.example.test/search"},
            fetcher=fetch,
        )
    except ValueError as exc:
        assert "provider DuckDuckGo layout changed or blocked" in str(exc)
    else:
        raise AssertionError("layout change must not be treated as empty success")


def test_provider_circuit_breaker_opens_and_retries_after_five_minutes(monkeypatch):
    from nsoh.web import search as search_module

    monkeypatch.delenv("NSOH_BRAVE_API_KEY", raising=False)
    search_module._CIRCUITS.clear()
    now = [1000.0]
    calls = []

    def fetch(url, policy):
        calls.append(url)
        raise OSError("provider unavailable")

    for _ in range(3):
        try:
            search(
                "python",
                config={"web_searx_url": "https://searx.example.test/search"},
                fetcher=fetch,
                clock=lambda: now[0],
            )
        except ValueError:
            pass
        else:
            raise AssertionError("failed providers must not return success")
    after_failures = len(calls)
    assert after_failures == 6

    try:
        search(
            "python",
            config={"web_searx_url": "https://searx.example.test/search"},
            fetcher=fetch,
            clock=lambda: now[0],
        )
    except ValueError:
        pass
    assert len(calls) == after_failures

    now[0] += 300
    try:
        search(
            "python",
            config={"web_searx_url": "https://searx.example.test/search"},
            fetcher=fetch,
            clock=lambda: now[0],
        )
    except ValueError:
        pass
    assert len(calls) == after_failures + 2
    search_module._CIRCUITS.clear()


def test_search_api_fetch_skips_robots_but_uses_rate_limiter():
    class Response:
        headers: ClassVar[dict[str, str]] = {"Content-Type": "text/plain"}
        consumed = False

        def getcode(self):
            return 200

        def read(self, size=-1):
            if self.consumed:
                return b""
            self.consumed = True
            return b"ok"

        def close(self):
            pass

    class Opener:
        def __init__(self):
            self.requests = []

        def open(self, request, timeout):
            self.requests.append(request)
            return Response()

    class RateLimiter:
        def __init__(self):
            self.hosts = []

        def wait(self, host):
            self.hosts.append(host)

    opener = Opener()
    limiter = RateLimiter()
    fetched = safe_fetch(
        "https://html.duckduckgo.com/html/",
        {
            "respect_robots": False,
            "rate_limiter": limiter,
            "method": "POST",
            "data": "q=python",
        },
        resolver=lambda host, port: ["93.184.216.34"],
        opener=opener,
    )
    assert fetched.text == "ok"
    assert len(opener.requests) == 1
    assert opener.requests[0].get_method() == "POST"
    assert opener.requests[0].data == b"q=python"
    assert limiter.hosts == ["html.duckduckgo.com"]


def test_searx_html_layout_change_has_provider_diagnostic():
    class Response:
        text = "<html><body>captcha</body></html>"

    try:
        _search_searx(
            "python",
            "https://searx.example.test/search",
            {"respect_robots": False},
            lambda url, policy: Response(),
        )
    except ValueError as exc:
        assert str(exc) == "provider SearXNG layout changed or blocked"
    else:
        raise AssertionError("HTML challenge response must be identified")


def test_keyless_fallback_shortens_the_query_and_names_the_provider():
    from nsoh.web import search as search_module

    search_module._CIRCUITS.clear()
    asked = []

    def fetch(url, policy):
        if "api.github.com" in url:
            asked.append(url)
            items = [] if len(asked) == 1 else [{"html_url": "https://github.com/a/b", "full_name": "a/b"}]
            return _fetched({"items": items}, url)
        return _fetched({"items": [], "query": {"search": []}}, url)

    results = search_module.search_keyless("how to build Windows OS isolation backend job object", fetcher=fetch)
    assert results[0]["provider"] == "GitHub" and len(asked) == 2
    search_module._CIRCUITS.clear()
