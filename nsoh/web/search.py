"""Provider chain for web search; NSOH_BRAVE_API_KEY is read only by net.py."""

import json
import threading
import time
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit, urlunsplit

from nsoh.web.net import brave_search_fetch, has_brave_api_key, safe_fetch
from nsoh.web.policy import normalize_url

_CIRCUITS = {}
_CIRCUIT_LOCK = threading.Lock()


def _config_value(config, name: str, default=None):
    if isinstance(config, dict):
        return config.get(name, default)
    return getattr(config, name, default)


def _payload(response) -> dict:
    if response is None:
        return {}
    if isinstance(response, dict):
        return response
    try:
        parsed = json.loads(response.text)
    except (AttributeError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"provider returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise TypeError("provider returned a non-object JSON response")
    return parsed


def _normalize_results(results, provider: str, *, url_key="url", snippet_keys=("content", "description")) -> list[dict]:
    if not isinstance(results, list):
        raise TypeError("provider result list is malformed")
    normalized = []
    for item in results:
        if not isinstance(item, dict):
            continue
        url = item.get(url_key)
        title = item.get("title") or ""
        if not isinstance(url, str) or not isinstance(title, str):
            continue
        try:
            clean_url = normalize_url(url)
        except ValueError:
            continue
        snippet = ""
        for key in snippet_keys:
            value = item.get(key)
            if isinstance(value, str):
                snippet = value
                break
        normalized.append(
            {
                "title": title.strip() or clean_url,
                "url": clean_url,
                "snippet": " ".join(snippet.split())[:300],
                "provider": provider,
            }
        )
    return normalized


def _searx_url(base: str, query: str) -> str:
    parsed = urlsplit(base)
    values = dict(parse_qsl(parsed.query, keep_blank_values=True))
    values.update(q=query, format="json")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(values), ""))


def _search_searx(query: str, base: str, policy, fetcher) -> list[dict]:
    url = _searx_url(base, query)
    response = fetcher(url, {**policy, "respect_robots": False})
    text = getattr(response, "text", "")
    if isinstance(text, str) and (
        text.lstrip().startswith("<")
        or any(marker in text.casefold() for marker in ("captcha", "challenge-form"))
    ):
        raise ValueError("provider SearXNG layout changed or blocked")
    try:
        results = _payload(response).get("results", [])
    except ValueError as exc:
        raise ValueError("provider SearXNG layout changed or blocked") from exc
    return _normalize_results(results, "SearXNG")


def _search_brave(query: str, policy, brave_fetcher) -> list[dict]:
    response = brave_fetcher(query, {**policy, "respect_robots": False})
    if response is None:
        return []
    web = _payload(response).get("web", {})
    if not isinstance(web, dict):
        raise TypeError("Brave returned a malformed web result")
    return _normalize_results(
        web.get("results", []),
        "Brave Search",
        snippet_keys=("description",),
    )


class _DuckDuckGoParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self._active = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        class_value = attrs.get("class")
        classes = class_value.split() if isinstance(class_value, str) else []
        if tag == "a" and "result__a" in classes:
            self._active = {"url": attrs.get("href", ""), "title": ""}
        elif tag == "a" and "result__snippet" in classes and self.results:
            self._active = {"snippet": ""}
            self.results[-1]["_snippet_active"] = True

    def handle_endtag(self, tag):
        if tag == "a" and self._active is not None:
            if "url" in self._active:
                self.results.append({**self._active, "snippet": ""})
            elif "snippet" in self._active and self.results:
                self.results[-1]["snippet"] = self._active["snippet"]
                self.results[-1].pop("_snippet_active", None)
            self._active = None

    def handle_data(self, data):
        if self._active is not None:
            key = "title" if "url" in self._active else "snippet"
            self._active[key] += data


def _search_duckduckgo(query: str, policy, fetcher) -> list[dict]:
    response = fetcher(
        "https://html.duckduckgo.com/html/",
        {
            **policy,
            "method": "POST",
            "data": urlencode({"q": query}),
        },
    )
    html = getattr(response, "text", None)
    if not isinstance(html, str):
        raise TypeError("provider DuckDuckGo layout changed or blocked")
    lowered = html.casefold()
    if any(
        marker in lowered
        for marker in ("captcha", "challenge-form", "bot detection", "unusual traffic")
    ):
        raise ValueError("provider DuckDuckGo layout changed or blocked")

    parser = _DuckDuckGoParser()
    parser.feed(html)
    results = []
    for item in parser.results:
        href = item.get("url", "")
        parsed = urlsplit(href)
        if parsed.hostname and parsed.hostname.casefold().endswith("duckduckgo.com"):
            target = parse_qs(parsed.query).get("uddg", [])
            href = target[0] if target else ""
        if href:
            results.append(
                {
                    "url": href,
                    "title": item.get("title", ""),
                    "content": item.get("snippet", ""),
                }
            )
    if not results and query.strip():
        raise ValueError("provider DuckDuckGo layout changed or blocked")
    return _normalize_results(results, "DuckDuckGo")


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def _plain_text(value: str) -> str:
    parser = _TextParser()
    parser.feed(value)
    return " ".join(" ".join(parser.parts).split())


def _search_wikipedia(query: str, policy, fetcher) -> list[dict]:
    url = "https://en.wikipedia.org/w/api.php?" + urlencode(
        {"action": "query", "list": "search", "srsearch": query, "format": "json"}
    )
    payload = _payload(fetcher(url, policy))
    items = payload.get("query", {}).get("search", [])
    if not isinstance(items, list):
        raise TypeError("Wikipedia returned malformed search results")
    results = [
        {
            "title": item.get("title", ""),
            "url": f"https://en.wikipedia.org/?curid={item['pageid']}",
            "content": _plain_text(item.get("snippet", "")),
        }
        for item in items
        if isinstance(item, dict) and isinstance(item.get("pageid"), int)
    ]
    return _normalize_results(results, "Wikipedia")


def _search_arxiv(query: str, policy, fetcher) -> list[dict]:
    url = "https://export.arxiv.org/api/query?" + urlencode(
        {"search_query": f"all:{query}", "start": 0, "max_results": 5}
    )
    response = fetcher(url, policy)
    try:
        root = ET.fromstring(response.text)
    except (AttributeError, TypeError, ET.ParseError) as exc:
        raise ValueError("arXiv returned malformed Atom results") from exc
    atom = "{http://www.w3.org/2005/Atom}"
    results = []
    for entry in root.findall(f"{atom}entry"):
        link = entry.find(f"{atom}id")
        title = entry.find(f"{atom}title")
        summary = entry.find(f"{atom}summary")
        results.append(
            {
                "url": link.text if link is not None and link.text else "",
                "title": title.text if title is not None and title.text else "",
                "content": summary.text if summary is not None and summary.text else "",
            }
        )
    return _normalize_results(results, "arXiv")


def _search_pypi(query: str, policy, fetcher) -> list[dict]:
    package = query.strip()
    url = f"https://pypi.org/pypi/{quote(package, safe='')}/json"
    info = _payload(fetcher(url, policy)).get("info", {})
    if not isinstance(info, dict):
        raise TypeError("PyPI returned malformed package information")
    name = info.get("name", package)
    project_urls = info.get("project_urls")
    project_url = next(iter(project_urls.values()), "") if isinstance(project_urls, dict) else ""
    if not isinstance(project_url, str) or not project_url:
        project_url = f"https://pypi.org/project/{quote(str(name), safe='')}/"
    return _normalize_results(
        [{"url": project_url, "title": name, "content": info.get("summary", "")}],
        "PyPI",
    )


def _search_github(query: str, policy, fetcher) -> list[dict]:
    url = "https://api.github.com/search/repositories?" + urlencode({"q": query})
    items = _payload(fetcher(url, policy)).get("items", [])
    if not isinstance(items, list):
        raise TypeError("GitHub returned malformed search results")
    results = [
        {
            "url": item.get("html_url", ""),
            "title": item.get("full_name", ""),
            "content": item.get("description", "") or "",
        }
        for item in items
        if isinstance(item, dict)
    ]
    return _normalize_results(results, "GitHub")


def _search_stackexchange(query: str, policy, fetcher) -> list[dict]:
    url = "https://api.stackexchange.com/2.3/search/advanced?" + urlencode(
        {"site": "stackoverflow", "q": query}
    )
    items = _payload(fetcher(url, policy)).get("items", [])
    if not isinstance(items, list):
        raise TypeError("StackExchange returned malformed search results")
    results = [
        {
            "url": item.get("link", ""),
            "title": item.get("title", ""),
            "content": _plain_text(item.get("excerpt", "")),
        }
        for item in items
        if isinstance(item, dict)
    ]
    return _normalize_results(results, "StackExchange")


def _provider_open(provider: str, clock) -> bool:
    now = clock()
    with _CIRCUIT_LOCK:
        state = _CIRCUITS.get(provider)
        if state is None:
            return False
        if state["opened_until"] > now:
            return True
        if state["opened_until"]:
            _CIRCUITS.pop(provider, None)
    return False


def _provider_result(provider: str, succeeded: bool, clock) -> None:
    with _CIRCUIT_LOCK:
        if succeeded:
            _CIRCUITS.pop(provider, None)
            return
        state = _CIRCUITS.setdefault(
            provider, {"failures": 0, "opened_until": 0.0}
        )
        state["failures"] += 1
        if state["failures"] >= 3:
            state["opened_until"] = clock() + 5 * 60


def _try_provider(provider: str, callback, failures: list[str], clock):
    if _provider_open(provider, clock):
        return None
    try:
        results = callback()
    except Exception as exc:  # noqa: BLE001
        _provider_result(provider, False, clock)
        message = str(exc)
        if message.startswith("provider ") and "layout changed or blocked" in message:
            failures.append(message)
        else:
            failures.append(f"{provider}: {type(exc).__name__}")
        return None
    if results:
        _provider_result(provider, True, clock)
        return results
    _provider_result(provider, False, clock)
    failures.append(f"provider {provider} layout changed or blocked")
    return None


_FILLER = {"a", "an", "and", "the", "to", "for", "of", "on", "in", "how", "with", "what", "is", "do", "can", "from",
           # words that describe the request more than the subject
           "build", "create", "design", "architecture", "backend", "system", "implementation", "os", "best"}


def search_keyless(query: str, k: int = 5, *, fetcher=safe_fetch, clock=time.monotonic) -> list[dict]:
    """Official keyless APIs, used when no general web engine answers. They match keywords, so a long query is
    shortened until something is found. Each result names its provider."""
    policy = {"respect_robots": False}
    words = [w for w in query.split() if w.lower().strip("?.,") not in _FILLER] or query.split()
    shorter = list(dict.fromkeys(" ".join(words[:n]) for n in (len(words), 4, 2)))
    found = []
    for name, callback in (("github", _search_github), ("stackexchange", _search_stackexchange),
                           ("wikipedia", _search_wikipedia)):
        if _provider_open(name, clock):
            continue
        for attempt in shorter:
            try:
                results = callback(attempt, policy, fetcher)
            except Exception:  # noqa: BLE001
                _provider_result(name, False, clock)
                break
            if results:        # an empty answer is a normal miss here, not a broken provider
                found.append(results)
                break
    mixed = [group[i] for i in range(k) for group in found if i < len(group)]   # take turns between sources
    return mixed[:k]


def search(
    query: str,
    source: str = "auto",
    *,
    config=None,
    fetcher=safe_fetch,
    brave_fetcher=brave_search_fetch,
    k: int = 5,
    clock=None,
) -> list[dict]:
    """Search configured general providers in order, never returning empty success."""
    if not isinstance(query, str) or not query.strip() or len(query) > 300:
        raise ValueError("query must contain 1-300 characters")
    if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= 8:
        raise ValueError("k must be a whole number from 1 to 8")

    clock = clock or time.monotonic
    policy = {"respect_robots": False}
    specialized = {
        "wikipedia": _search_wikipedia,
        "arxiv": _search_arxiv,
        "pypi": _search_pypi,
        "github": _search_github,
        "stackexchange": _search_stackexchange,
    }
    if source in specialized:
        failures = []
        results = _try_provider(
            source,
            lambda: specialized[source](query, policy, fetcher),
            failures,
            clock,
        )
        if results is None:
            raise ValueError(
                failures[-1] if failures else f"provider {source} circuit is open"
            )
        return results[:k]
    if source not in {"auto", "web"}:
        raise ValueError("source must be auto, web, wikipedia, arxiv, pypi, github, or stackexchange")

    searx = _config_value(config, "web_searx_url")
    failures = []
    if isinstance(searx, str) and searx.strip():
        results = _try_provider(
            "SearXNG",
            lambda: _search_searx(query, searx.strip(), policy, fetcher),
            failures,
            clock,
        )
        if results:
            return results[:k]

    if has_brave_api_key():
        results = _try_provider(
            "Brave Search",
            lambda: _search_brave(query, policy, brave_fetcher),
            failures,
            clock,
        )
        if results:
            return results[:k]

    results = _try_provider(
        "DuckDuckGo",
        lambda: _search_duckduckgo(query, policy, fetcher),
        failures,
        clock,
    )
    if results:
        return results[:k]
    if failures:
        raise ValueError("no search provider returned results (" + "; ".join(failures) + ")")
    raise ValueError("no search provider is configured or available")
