"""Model-facing web access tools."""

import hashlib
import weakref
from datetime import datetime, timezone
from urllib.parse import urlsplit

from nsoh.tools.registry import Tool, ToolContext, ToolResult
from nsoh.web.browse import BrowseSession
from nsoh.web.extract import extract_content
from nsoh.web.net import safe_fetch
from nsoh.web.policy import WEB_OFF_MESSAGE, normalize_url, web_access_enabled
from nsoh.web.search import search, search_keyless

# Fallback state is keyed by weak session references, never by id(session).  Object
# IDs may be reused after a session is collected, which can leak another session's
# cached pages into the new session.
_WEB_FETCH_CACHE: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_WEB_BROWSE_SESSIONS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_PAGE_CHARS = 6000
_SEARCH_SOURCES = (
    "auto",
    "web",
    "wikipedia",
    "arxiv",
    "pypi",
    "github",
    "stackoverflow",
)


def web_search(args: dict, ctx: ToolContext) -> ToolResult:
    if not web_access_enabled(ctx.cfg):
        return ToolResult(False, WEB_OFF_MESSAGE, mutated=False)
    if ctx.perms is None:
        return ToolResult(
            False,
            "web search needs approval; no permission policy is attached",
            mutated=False,
        )

    query = args.get("query")
    source = args.get("source", "auto")
    k = args.get("k", 5)
    if not isinstance(query, str) or len(query) > 300:
        return ToolResult(False, "bad arguments for web_search: query must be at most 300 characters", mutated=False)
    if source not in _SEARCH_SOURCES:
        return ToolResult(False, "bad arguments for web_search: invalid source", mutated=False)
    if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= 8:
        return ToolResult(False, "bad arguments for web_search: k must be an integer from 1 to 8", mutated=False)

    target = f"search:{source} {query}"
    authorized, reason = ctx.perms.authorize("web", target, "remote")
    if not authorized:
        return ToolResult(False, f"web search denied: {reason}", mutated=False)

    search_source = "stackexchange" if source == "stackoverflow" else source
    try:
        results = search(
            query,
            source=search_source,
            config=ctx.cfg,
            k=k,
        )
    except ValueError as exc:
        # no web engine answered: use official keyless APIs rather than leaving the model with nothing
        results = search_keyless(query, k) if source in ("auto", "web") and "no search provider" in str(exc) else []
        if not results:
            return ToolResult(False, f"{exc}. For general web search set NSOH_BRAVE_API_KEY, or web_searx_url "
                                     "in .nsoh/config.json", mutated=False)
    if not results:
        return ToolResult(False, "web search returned no results", mutated=False)

    lines = []
    for rank, item in enumerate(results, start=1):
        title = " ".join(str(item.get("title", "")).split())
        url = str(item.get("url", ""))
        snippet = " ".join(str(item.get("snippet", "")).split())
        provider = " ".join(str(item.get("provider", "")).split())
        host = urlsplit(url).hostname or "unknown host"
        lines.append(
            f"[web] untrusted content from {host}\n"
            f"{rank}. {title} | {url} | {snippet} | {provider}"
        )
    output = "\n".join(lines)
    fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    receipt = {
        "url": str(results[0].get("url", "")),
        "fetched_at": fetched_at,
        "sha256": hashlib.sha256(output.encode("utf-8")).hexdigest(),
    }
    return ToolResult(True, output, mutated=False, receipt=receipt)


WEB_SEARCH_TOOL = Tool(
    name="web_search",
    description="Search the web and return ranked, compact results.",
    params={
        "query": ("string", True, "Search query, at most 300 characters."),
        "source": ("string", False, "Search provider source."),
        "k": ("integer", False, "Number of results to return, from 1 to 8."),
    },
    fn=web_search,
    readonly=True,
    local_only=True,
    param_schemas={
        "query": {"type": "string", "maxLength": 300},
        "source": {"type": "string", "enum": list(_SEARCH_SOURCES)},
        "k": {"type": "integer", "minimum": 1, "maximum": 8},
    },
)


def _header_value(headers, name: str) -> str:
    return next(
        (str(value) for key, value in headers.items() if key.casefold() == name.casefold()),
        "",
    )


def _extracted_parts(extracted):
    if isinstance(extracted, dict):
        return extracted.get("text", ""), extracted.get("links", [])
    if isinstance(extracted, str):
        marker = "\n\nLinks:\n"
        if marker in extracted:
            text, link_section = extracted.rsplit(marker, 1)
            links = []
            for line in link_section.splitlines():
                line = line.strip()
                if not line.startswith("[") or "] " not in line:
                    continue
                number_text, link = line[1:].split("] ", 1)
                url, separator, label = link.partition(" | ")
                if number_text.isdigit() and separator and urlsplit(url).scheme in {"http", "https"}:
                    links.append(
                        {"number": int(number_text), "url": url, "text": label}
                    )
            if links:
                return text, links
        return extracted, []
    return getattr(extracted, "text", ""), getattr(extracted, "links", [])


def _format_links(links) -> str:
    lines = []
    for index, link in enumerate(links[:25], start=1):
        if isinstance(link, dict):
            number = link.get("n", link.get("number", index))
            url = link.get("url", "")
            text = link.get("text", link.get("anchor", ""))
        elif isinstance(link, (tuple, list)) and len(link) >= 2:
            if len(link) >= 3:
                number, url, text = link[:3]
            else:
                number, url = index, link[0]
                text = link[1]
        elif hasattr(link, "url"):
            number = getattr(link, "n", getattr(link, "number", index))
            url = link.url
            text = getattr(link, "text", getattr(link, "anchor", ""))
        else:
            continue
        lines.append(f"[{number}] {url} | {' '.join(str(text).split())}")
    return "\n".join(lines)


def _links_for_browse(links):
    normalized = []
    for index, link in enumerate(links, start=1):
        if isinstance(link, dict):
            number = link.get("number", link.get("n", index))
            url = link.get("url", "")
            text = link.get("text", link.get("anchor", ""))
        elif isinstance(link, (tuple, list)) and len(link) >= 2:
            if len(link) >= 3:
                number, url, text = link[:3]
            else:
                number, url, text = index, link[0], link[1]
        elif hasattr(link, "url"):
            number = getattr(link, "number", getattr(link, "n", index))
            url = link.url
            text = getattr(link, "text", getattr(link, "anchor", ""))
        else:
            continue
        normalized.append({"number": number, "url": url, "text": text})
    return normalized


def _format_passages(passages) -> str:
    if isinstance(passages, dict):
        passages = passages.get("passages", [passages])
    lines = []
    for passage in passages:
        if isinstance(passage, dict):
            page_number = passage.get("page", passage.get("page_number", 1))
            text = passage.get("text", passage.get("passage", ""))
        else:
            page_number = getattr(passage, "page", getattr(passage, "page_number", 1))
            text = getattr(passage, "text", str(passage))
        lines.append(f"[page {page_number}] {' '.join(str(text).split())}")
    return "\n".join(lines)


def _session_fetch_cache(session) -> dict:
    """Return fetch state owned by this live session, without retaining dead sessions."""
    if session is None:
        return {}

    cache = getattr(session, "web_fetches", None)
    if isinstance(cache, dict):
        return cache

    cache = {}
    try:
        session.web_fetches = cache
        return cache
    except (AttributeError, TypeError):
        # Some lightweight session-like objects disallow attributes.  Weak keys
        # preserve their cache while the session is alive without risking ID reuse.
        try:
            cache = _WEB_FETCH_CACHE.get(session)
            if cache is None:
                cache = {}
                _WEB_FETCH_CACHE[session] = cache
            return cache
        except TypeError:
            # Non-weak-referenceable objects cannot safely own cross-call state.
            return {}


def _browse_session(session, config) -> BrowseSession:
    if session is None:
        return BrowseSession()

    browse = getattr(session, "web_browse_session", None)
    if isinstance(browse, BrowseSession):
        return browse

    browse = BrowseSession()
    try:
        session.web_browse_session = browse
        return browse
    except (AttributeError, TypeError):
        # Keep a fallback only for weak-referenceable sessions.  Never key this
        # state by id(session): IDs can be recycled after the old session dies.
        try:
            existing = _WEB_BROWSE_SESSIONS.get(session)
            if existing is not None:
                return existing
            _WEB_BROWSE_SESSIONS[session] = browse
        except TypeError:
            pass
        return browse


def web_fetch(args: dict, ctx: ToolContext) -> ToolResult:
    if not web_access_enabled(ctx.cfg):
        return ToolResult(False, WEB_OFF_MESSAGE, mutated=False)
    if ctx.perms is None:
        return ToolResult(
            False,
            "web fetch needs approval; no permission policy is attached",
            mutated=False,
        )

    raw_url = args.get("url")
    try:
        url = normalize_url(raw_url)
    except ValueError as exc:
        return ToolResult(False, str(exc), mutated=False)
    page = args.get("page", 1)
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        return ToolResult(False, "bad arguments for web_fetch: page must be a positive integer", mutated=False)
    query = args.get("query")
    if query is not None and (not isinstance(query, str) or not query.strip()):
        return ToolResult(False, "bad arguments for web_fetch: query must be non-empty text", mutated=False)
    links_requested = args.get("links", False)
    if not isinstance(links_requested, bool):
        return ToolResult(False, "bad arguments for web_fetch: links must be a boolean", mutated=False)

    authorized, reason = ctx.perms.authorize("web", url, "remote")
    if not authorized:
        return ToolResult(False, f"web fetch denied: {reason}", mutated=False)

    fetch_cache = _session_fetch_cache(ctx.session)
    cached = fetch_cache.get(url)
    cache_status = "hit" if cached is not None else "miss"
    if cached is None:
        policy = {
            "respect_robots": getattr(ctx.cfg, "web_respect_robots", True),
        }
        try:
            fetched = safe_fetch(url, policy)
        except ValueError as exc:
            message = str(exc)
            if "private" in message.casefold() or "loopback" in message.casefold():
                message = "blocked: private address"
            return ToolResult(False, message, mutated=False)
        except (OSError, TimeoutError) as exc:
            return ToolResult(False, f"web fetch failed for {urlsplit(url).hostname}: {exc}", mutated=False)

        final_url = normalize_url(fetched.url)
        host = urlsplit(url).hostname or ""
        if fetched.status < 200 or fetched.status >= 300:
            return ToolResult(
                False,
                f"HTTP {fetched.status} from host {host}; try web_search source=... or another URL",
                mutated=False,
            )
        try:
            content_type = _header_value(fetched.headers, "Content-Type")
            extracted = extract_content(
                fetched.body, content_type, base_url=fetched.url
            )
        except ValueError as exc:
            message = str(exc)
            if "JavaScript-rendered page detected" in message:
                message = "page is JavaScript-only; look for a docs/raw/API URL"
            return ToolResult(False, message, mutated=False)
        text, extracted_links = _extracted_parts(extracted)
        if not isinstance(text, str) or not text.strip():
            return ToolResult(False, "web fetch returned no readable content", mutated=False)
        cached = {
            "final_url": final_url,
            "status": fetched.status,
            "content_type": content_type.split(";", 1)[0] or "unknown",
            "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "sha256": hashlib.sha256(fetched.body).hexdigest(),
            "text": text,
            "links": extracted_links,
        }
        fetch_cache[url] = cached

    pages = [
        cached["text"][start:start + _PAGE_CHARS]
        for start in range(0, len(cached["text"]), _PAGE_CHARS)
    ]
    if page > len(pages):
        return ToolResult(False, f"web fetch page {page} is unavailable; page count is {len(pages)}", mutated=False)
    header = (
        f"[web] {cached['final_url']} | HTTP {cached['status']} | {cached['content_type']} | "
        f"fetched {cached['fetched_at']} | page {page}/{len(pages)} | cache: {cache_status}"
    )
    browse = _browse_session(ctx.session, ctx.cfg)
    browse_page = {**cached, "links": _links_for_browse(cached["links"])}
    browse.fetch(url, lambda _url: browse_page)
    host = urlsplit(cached["final_url"]).hostname or urlsplit(url).hostname or "unknown host"
    untrusted_prefix = f"[web] untrusted content from {host}"
    parts = [untrusted_prefix, header]
    if cached["final_url"] != url:
        parts.append(f"redirected from {url} to {cached['final_url']}")
    if query:
        passages = browse.search_passages(query)
        passage_text = _format_passages(passages)
        if not passage_text:
            return ToolResult(False, "web fetch found no passages matching the query", mutated=False)
        parts.append(passage_text)
    else:
        parts.append(pages[page - 1])
    if links_requested:
        link_text = _format_links(cached["links"])
        if link_text:
            parts.append(link_text)
    output = "\n".join(parts)
    full_display = "\n".join(
        [
            untrusted_prefix,
            header,
            cached["text"],
            _format_links(cached["links"]) if links_requested else "",
        ]
    ).rstrip()
    budget = ctx.view_chars if isinstance(ctx.view_chars, int) and ctx.view_chars > 0 else 6000
    receipt = {
        "url": cached["final_url"],
        "fetched_at": cached["fetched_at"],
        "sha256": cached["sha256"],
    }
    return ToolResult(
        True, output[:budget], display=full_display, mutated=False, receipt=receipt
    )


WEB_FETCH_TOOL = Tool(
    name="web_fetch",
    description=(
        "Fetch a public web page and return a bounded, cleaned view. Use query to retrieve relevant "
        "passages instead of reading whole pages. Cite the source URL and fetch date in final answers."
    ),
    params={
        "url": ("string", True, "HTTP or HTTPS URL to fetch."),
        "query": ("string", False, "Return the most relevant passages."),
        "page": ("integer", False, "Page number of a previously fetched long result."),
        "links": ("boolean", False, "Include numbered links from the page."),
    },
    fn=web_fetch,
    readonly=True,
    local_only=True,
    param_schemas={
        "url": {"type": "string", "minLength": 1},
        "query": {"type": "string", "minLength": 1},
        "page": {"type": "integer", "minimum": 1},
        "links": {"type": "boolean"},
    },
)


class _FollowFetchError(Exception):
    def __init__(self, result: ToolResult):
        self.result = result


def web_follow(args: dict, ctx: ToolContext) -> ToolResult:
    if not web_access_enabled(ctx.cfg):
        return ToolResult(False, WEB_OFF_MESSAGE, mutated=False)
    if ctx.perms is None:
        return ToolResult(
            False,
            "web follow needs approval; no permission policy is attached",
            mutated=False,
        )

    number = args.get("n")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        return ToolResult(False, "bad arguments for web_follow: n must be a positive integer", mutated=False)
    query = args.get("query")
    if query is not None and (not isinstance(query, str) or not query.strip()):
        return ToolResult(False, "bad arguments for web_follow: query must be non-empty text", mutated=False)
    page = args.get("page", 1)
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        return ToolResult(False, "bad arguments for web_follow: page must be a positive integer", mutated=False)

    browse = _browse_session(ctx.session, ctx.cfg)
    result: ToolResult | None = None

    def fetch_link(target: str) -> dict:
        nonlocal result
        fetch_args = {"url": target, "page": page}
        if query is not None:
            fetch_args["query"] = query
        result = web_fetch(fetch_args, ctx)
        if not result.ok:
            raise _FollowFetchError(result)
        normalized_target = normalize_url(target)
        fetch_cache = _session_fetch_cache(ctx.session)
        cached = fetch_cache.get(normalized_target)
        if not isinstance(cached, dict):
            raise _FollowFetchError(
                ToolResult(False, "web follow could not retrieve the fetched page from session cache", mutated=False)
            )
        return cached

    try:
        browse.follow(number, fetch_link)
    except _FollowFetchError as exc:
        return exc.result
    except ValueError as exc:
        return ToolResult(False, f"web follow failed: {exc}", mutated=False)
    if result is None:
        # BrowseSession intentionally avoids invoking its fetcher for an URL it
        # already fetched this turn.  Re-enter web_fetch to format that cached page
        # as a normal ToolResult (including its receipt); the session fetch cache
        # prevents another network request.
        current = browse.current_page
        if not isinstance(current, dict) or not isinstance(current.get("url"), str):
            return ToolResult(False, "web follow failed: the selected link was not fetched", mutated=False)
        cached_args = {"url": current["url"], "page": page}
        if query is not None:
            cached_args["query"] = query
        result = web_fetch(cached_args, ctx)
    return result


WEB_FOLLOW_TOOL = Tool(
    name="web_follow",
    description="Follow a numbered link from the most recently fetched page.",
    params={
        "n": ("integer", True, "Number of the link to follow."),
        "query": ("string", False, "Return the most relevant passages."),
        "page": ("integer", False, "Page number of a previously fetched long result."),
    },
    fn=web_follow,
    readonly=True,
    local_only=True,
    param_schemas={
        "n": {"type": "integer", "minimum": 1},
        "query": {"type": "string", "minLength": 1},
        "page": {"type": "integer", "minimum": 1},
    },
)


WEB_TOOLS = [WEB_SEARCH_TOOL, WEB_FETCH_TOOL, WEB_FOLLOW_TOOL]
