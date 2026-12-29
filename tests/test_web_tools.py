from types import SimpleNamespace
from typing import ClassVar

from nsoh.tools.registry import Registry, ToolContext
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.permissions import Permissions
from nsoh.web.net import Fetched
from nsoh.web.policy import set_web_access_enabled
from nsoh.web.tools import WEB_FETCH_TOOL, WEB_SEARCH_TOOL


def _context(tmp_path, monkeypatch, *, enabled=True, perms=None, session=None, view_chars=0):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    cfg = HarnessConfig.load(tmp_path / "repo")
    if enabled:
        set_web_access_enabled(cfg, True)
    return ToolContext(
        ws=None,
        mem=None,
        cfg=cfg,
        perms=perms,
        session=session,
        view_chars=view_chars,
    )


def test_web_search_tool_runs_through_registry_and_formats_compact_ranked_results(
    tmp_path, monkeypatch
):
    from nsoh.web import tools

    calls = []

    def fake_search(query, source, *, config, k):
        calls.append((query, source, k, config))
        return [
            {
                "title": "Python docs",
                "url": "https://docs.python.org/",
                "snippet": "Official Python documentation.",
                "provider": "DuckDuckGo",
            },
            {
                "title": "Python tutorial",
                "url": "https://tutorial.example/",
                "snippet": "A concise tutorial.",
                "provider": "SearXNG",
            },
        ]

    monkeypatch.setattr(tools, "search", fake_search)
    ctx = _context(tmp_path, monkeypatch, perms=Permissions(None, mode="auto"))
    registry = Registry([WEB_SEARCH_TOOL])
    query = "p" * 300
    result = registry.call(
        "web_search",
        {"query": query, "source": "auto", "k": 8},
        ctx,
    )

    assert result.ok
    assert calls == [(query, "auto", 8, ctx.cfg)]
    assert result.output.splitlines() == [
        "[web] untrusted content from docs.python.org",
        "1. Python docs | https://docs.python.org/ | Official Python documentation. | DuckDuckGo",
        "[web] untrusted content from tutorial.example",
        "2. Python tutorial | https://tutorial.example/ | A concise tutorial. | SearXNG",
    ]
    assert registry.tools["web_search"].readonly
    assert registry.tools["web_search"].local_only


def test_web_search_stackoverflow_source_maps_to_stackexchange_parser(
    tmp_path, monkeypatch
):
    from nsoh.web import tools

    calls = []

    def fake_search(query, source, *, config, k):
        calls.append(source)
        return [
            {
                "title": "Answer",
                "url": "https://stackoverflow.com/questions/1",
                "snippet": "Example answer.",
                "provider": "StackExchange",
            }
        ]

    monkeypatch.setattr(tools, "search", fake_search)
    ctx = _context(tmp_path, monkeypatch, perms=Permissions(None, mode="auto"))
    result = Registry([WEB_SEARCH_TOOL]).call(
        "web_search", {"query": "python", "source": "stackoverflow"}, ctx
    )
    assert result.ok
    assert calls == ["stackexchange"]


def test_web_search_tool_rejects_bad_limits_and_sources_before_calling_search(
    tmp_path, monkeypatch
):
    from nsoh.web import tools

    def unexpected_search(*args, **kwargs):
        raise AssertionError("invalid tool args must not search")

    monkeypatch.setattr(tools, "search", unexpected_search)
    ctx = _context(tmp_path, monkeypatch, perms=Permissions(None, mode="auto"))
    registry = Registry([WEB_SEARCH_TOOL])
    for args in (
        {"query": "x" * 301},
        {"query": "python", "k": 9},
        {"query": "python", "source": "stackexchange"},
    ):
        result = registry.call("web_search", args, ctx)
        assert not result.ok
        assert "bad arguments" in result.output


def test_web_search_tool_off_returns_exact_message_without_search(
    tmp_path, monkeypatch
):
    from nsoh.web import tools

    def unexpected_search(*args, **kwargs):
        raise AssertionError("disabled web access must not search")

    monkeypatch.setattr(tools, "search", unexpected_search)
    ctx = _context(tmp_path, monkeypatch, enabled=False, perms=None)
    result = Registry([WEB_SEARCH_TOOL]).call(
        "web_search", {"query": "python"}, ctx
    )
    assert not result.ok
    assert result.output == "web access is off: ask the human to run /web on"
    assert result.mutated is False


def test_web_search_without_permission_context_is_denied_before_search(
    tmp_path, monkeypatch
):
    from nsoh.web import tools

    def unexpected_search(*args, **kwargs):
        raise AssertionError("missing permission context must not search")

    monkeypatch.setattr(tools, "search", unexpected_search)
    ctx = _context(tmp_path, monkeypatch, perms=None)
    result = Registry([WEB_SEARCH_TOOL]).call(
        "web_search", {"query": "python"}, ctx
    )
    assert not result.ok
    assert "no permission policy is attached" in result.output
    assert result.mutated is False


def test_web_fetch_registry_tool_returns_header_clean_text_and_numbered_links(
    tmp_path, monkeypatch
):
    from nsoh.web import tools

    calls = []

    class Fetched:
        url = "https://docs.example.com/page"
        status = 200
        headers: ClassVar[dict[str, str]] = {"Content-Type": "text/html; charset=utf-8"}
        text = "<main><h1>Docs</h1><p>clean body</p></main>"
        body = text.encode("utf-8")

    def safe_fetch(url, policy):
        calls.append((url, policy))
        return Fetched()

    monkeypatch.setattr(tools, "safe_fetch", safe_fetch)
    monkeypatch.setattr(
        tools,
        "extract_content",
        lambda content, content_type, **kwargs: {
            "text": "# Docs\n\nclean body",
            "links": [{"n": 1, "url": "https://docs.example.com/api", "text": "API"}],
        },
    )
    ctx = _context(
        tmp_path,
        monkeypatch,
        perms=Permissions(None, mode="auto"),
        session=object(),
    )
    result = Registry([WEB_FETCH_TOOL]).call(
        "web_fetch",
        {"url": "https://docs.example.com/page", "links": True},
        ctx,
    )
    assert result.ok
    assert calls == [
        ("https://docs.example.com/page", {"respect_robots": True})
    ]
    assert result.output.startswith(
        "[web] untrusted content from docs.example.com\n"
        "[web] https://docs.example.com/page | HTTP 200 | text/html | fetched "
    )
    assert "# Docs\n\nclean body" in result.output
    assert "[1] https://docs.example.com/api | API" in result.output
    assert registry_tool_is_local_only(result, WEB_FETCH_TOOL)


def test_web_fetch_uses_safe_html_extraction(tmp_path, monkeypatch):
    from nsoh.web import tools

    fetched = Fetched(
        "https://docs.example.com/",
        200,
        {"Content-Type": "text/html; charset=utf-8"},
        b"<main><h1>Docs</h1><p>Visible text.</p>"
        b'<a href="https://docs.example.com/api">API</a>'
        b"<script>hidden secret</script></main>",
    )
    monkeypatch.setattr(tools, "safe_fetch", lambda url, policy: fetched)
    ctx = _context(
        tmp_path,
        monkeypatch,
        perms=Permissions(None, mode="auto"),
        session=object(),
    )
    extracted = Registry([WEB_FETCH_TOOL]).call(
        "web_fetch", {"url": "https://docs.example.com/", "links": True}, ctx
    )
    assert extracted.ok
    assert "# Docs" in extracted.output
    assert "Visible text." in extracted.output
    assert "hidden secret" not in extracted.output
    assert "[1] https://docs.example.com/api | API" in extracted.output


def test_web_fetch_limits_numbered_link_table_to_25_entries(tmp_path, monkeypatch):
    from nsoh.web import tools

    fetched = Fetched(
        "https://docs.example.com/",
        200,
        {"Content-Type": "text/plain"},
        b"Page text.",
    )
    links = [
        {"n": number, "url": f"https://docs.example.com/{number}", "text": f"Link {number}"}
        for number in range(1, 27)
    ]
    monkeypatch.setattr(tools, "safe_fetch", lambda url, policy: fetched)
    monkeypatch.setattr(
        tools,
        "extract_content",
        lambda content, content_type, **kwargs: {"text": "Page text.", "links": links},
    )
    ctx = _context(
        tmp_path,
        monkeypatch,
        perms=Permissions(None, mode="auto"),
        session=SimpleNamespace(),
    )
    result = Registry([WEB_FETCH_TOOL]).call(
        "web_fetch", {"url": "https://docs.example.com/", "links": True}, ctx
    )
    link_lines = [
        line for line in result.output.splitlines() if line.startswith("[") and line[1:2].isdigit()
    ]
    assert result.ok
    assert len(link_lines) == 25
    assert link_lines[0] == "[1] https://docs.example.com/1 | Link 1"
    assert "[26] https://docs.example.com/26 | Link 26" not in result.output


def test_web_fetch_query_uses_ranked_page_passages(tmp_path, monkeypatch):
    from nsoh.web import tools

    calls = []

    class Fetched:
        url = "https://docs.example.com/guide"
        status = 200
        headers: ClassVar[dict[str, str]] = {"Content-Type": "text/plain"}
        text = "all page text"
        body = text.encode("utf-8")

    monkeypatch.setattr(tools, "safe_fetch", lambda url, policy: Fetched())

    def rank(self, query):
        calls.append(query)
        return [{"page": 2, "text": "The relevant passage."}]

    monkeypatch.setattr(tools.BrowseSession, "search_passages", rank)
    ctx = _context(
        tmp_path,
        monkeypatch,
        perms=Permissions(None, mode="auto"),
        session=object(),
    )
    result = Registry([WEB_FETCH_TOOL]).call(
        "web_fetch",
        {"url": "https://docs.example.com/guide", "query": "relevant"},
        ctx,
    )
    assert result.ok
    assert calls == ["relevant"]
    assert "[page 2] The relevant passage." in result.output
    assert "all page text" not in result.output


def test_web_fetch_query_uses_the_existing_bm25_browse_ranker(tmp_path, monkeypatch):
    from nsoh.web import tools

    text = (
        "A guide to unrelated setup.\n\n"
        "Relevant term appears here with detailed usage examples.\n\n"
        "Additional unrelated reference material."
    )
    fetched = Fetched(
        "https://docs.example.com/guide",
        200,
        {"Content-Type": "text/plain"},
        text.encode("utf-8"),
    )
    monkeypatch.setattr(tools, "safe_fetch", lambda url, policy: fetched)
    ctx = _context(
        tmp_path,
        monkeypatch,
        perms=Permissions(None, mode="auto"),
        session=SimpleNamespace(),
    )
    result = Registry([WEB_FETCH_TOOL]).call(
        "web_fetch",
        {"url": "https://docs.example.com/guide", "query": "usage examples"},
        ctx,
    )
    assert result.ok
    assert "usage examples" in result.output.casefold()
    assert "[page 1]" in result.output
    assert "unrelated setup" not in result.output


def registry_tool_is_local_only(result, tool):
    return tool.readonly and tool.local_only and result.mutated is False


def test_web_fetch_respects_view_budget(tmp_path, monkeypatch):
    from nsoh.web import tools

    long_text = "A" * 12000

    class Fetched:
        url = "https://docs.example.com/long"
        status = 200
        headers: ClassVar[dict[str, str]] = {"Content-Type": "text/plain"}
        text = long_text
        body = long_text.encode("utf-8")

    monkeypatch.setattr(tools, "safe_fetch", lambda url, policy: Fetched())
    monkeypatch.setattr(tools, "extract_content", lambda content, content_type, **kwargs: {"text": long_text, "links": []})
    ctx = _context(
        tmp_path,
        monkeypatch,
        perms=Permissions(None, mode="auto"),
        session=SimpleNamespace(),
        view_chars=300,
    )
    result = Registry([WEB_FETCH_TOOL]).call(
        "web_fetch", {"url": "https://docs.example.com/long"}, ctx
    )
    assert result.ok
    assert len(result.output) <= 300


def test_web_fetch_keeps_full_text_and_paginates_from_session_cache(
    tmp_path, monkeypatch
):
    from nsoh.web import tools

    calls = []
    long_text = "A" * 12000

    class Fetched:
        url = "https://docs.example.com/long"
        status = 200
        headers: ClassVar[dict[str, str]] = {"Content-Type": "text/plain"}
        text = long_text
        body = long_text.encode("utf-8")

    def safe_fetch(url, policy):
        calls.append(url)
        return Fetched()

    monkeypatch.setattr(tools, "safe_fetch", safe_fetch)
    monkeypatch.setattr(tools, "extract_content", lambda content, content_type, **kwargs: {"text": long_text, "links": []})
    session = SimpleNamespace()
    ctx = _context(
        tmp_path,
        monkeypatch,
        perms=Permissions(None, mode="auto"),
        session=session,
        view_chars=300,
    )
    registry = Registry([WEB_FETCH_TOOL])
    first = registry.call("web_fetch", {"url": "https://docs.example.com/long"}, ctx)
    second = registry.call(
        "web_fetch", {"url": "https://docs.example.com/long", "page": 2}, ctx
    )
    assert first.ok and second.ok
    assert "[web] https://docs.example.com/long" in second.output
    assert "page 2/2" in second.output
    assert "cache: hit" in second.output
    assert calls == ["https://docs.example.com/long"]
    assert session.web_fetches["https://docs.example.com/long"]["text"] == long_text
    assert long_text in first.display
    assert long_text in second.display


def test_web_fetch_reports_http_errors_redirects_and_empty_successes(
    tmp_path, monkeypatch
):
    from nsoh.web import tools

    class Fetched:
        headers: ClassVar[dict[str, str]] = {"Content-Type": "text/html"}
        text = "<p>text</p>"
        body = text.encode("utf-8")

        def __init__(self, url, status):
            self.url = url
            self.status = status

    monkeypatch.setattr(
        tools,
        "safe_fetch",
        lambda url, policy: Fetched(url, 403),
    )
    monkeypatch.setattr(tools, "extract_content", lambda content, content_type, **kwargs: {"text": "denied", "links": []})
    ctx = _context(tmp_path, monkeypatch, perms=Permissions(None, mode="auto"), session=object())
    registry = Registry([WEB_FETCH_TOOL])
    forbidden = registry.call("web_fetch", {"url": "https://docs.example.com/private"}, ctx)
    assert not forbidden.ok
    assert "HTTP 403 from host docs.example.com" in forbidden.output
    assert "web_search source=" in forbidden.output

    monkeypatch.setattr(
        tools,
        "safe_fetch",
        lambda url, policy: Fetched("https://docs.example.com/new", 200),
    )
    redirected = registry.call("web_fetch", {"url": "https://docs.example.com/old"}, ctx)
    assert redirected.ok
    assert "redirected from https://docs.example.com/old to https://docs.example.com/new" in redirected.output

    monkeypatch.setattr(tools, "extract_content", lambda content, content_type, **kwargs: {"text": "", "links": []})
    empty = registry.call("web_fetch", {"url": "https://docs.example.com/empty"}, ctx)
    assert not empty.ok
    assert empty.output


def test_web_fetch_reports_private_address_and_javascript_only_errors(
    tmp_path, monkeypatch
):
    from nsoh.web import tools

    ctx = _context(
        tmp_path,
        monkeypatch,
        perms=Permissions(None, mode="auto"),
        session=object(),
    )
    registry = Registry([WEB_FETCH_TOOL])
    monkeypatch.setattr(
        tools,
        "safe_fetch",
        lambda url, policy: (_ for _ in ()).throw(
            ValueError("refused resolved address (private)")
        ),
    )
    blocked = registry.call("web_fetch", {"url": "http://127.0.0.1/"}, ctx)
    assert not blocked.ok
    assert blocked.output == "blocked: private address"

    body = (
        b"<html><body><main>Loading</main><script>"
        + b"const app = 1;" * 1000
        + b"</script></body></html>"
    )
    fetched = Fetched(
        "https://docs.example.com/app",
        200,
        {"Content-Type": "text/html"},
        body,
    )
    monkeypatch.setattr(tools, "safe_fetch", lambda url, policy: fetched)
    shell = registry.call(
        "web_fetch", {"url": "https://docs.example.com/app"}, ctx
    )
    assert not shell.ok
    assert "JavaScript-only" in shell.output
    assert "docs/raw/API URL" in shell.output


def test_web_follow_uses_current_page_links_and_forwards_query_and_page(
    tmp_path, monkeypatch
):
    from nsoh.web import tools
    from nsoh.web.tools import WEB_FOLLOW_TOOL

    root = "https://docs.example.com/"
    one = "https://docs.example.com/one"
    two = "https://docs.example.com/two"
    long_text = "A" * 12000
    bodies = {
        root: (
            "text/html",
            (
                b"<html><body><main><p>Root page.</p>"
                b'<a href="/one">One</a><a href="/two">Two</a></main></body></html>'
            ),
        ),
        one: ("text/plain", long_text.encode("utf-8")),
        two: (
            "text/plain",
            b"Unrelated intro.\n\nThe specific phrase is explained here.",
        ),
    }
    calls = []

    def safe_fetch(url, policy):
        calls.append(url)
        content_type, body = bodies[url]
        return Fetched(url, 200, {"Content-Type": content_type}, body)

    monkeypatch.setattr(tools, "safe_fetch", safe_fetch)
    ctx = _context(
        tmp_path,
        monkeypatch,
        perms=Permissions(None, mode="auto"),
        session=SimpleNamespace(),
    )
    registry = Registry([WEB_FETCH_TOOL, WEB_FOLLOW_TOOL])

    assert registry.call("web_fetch", {"url": root}, ctx).ok
    queried = registry.call(
        "web_follow", {"n": 2, "query": "specific phrase"}, ctx
    )
    assert queried.ok
    assert "specific phrase" in queried.output.casefold()
    assert calls == [root, two]

    # Following an already-fetched link must still return a normal ToolResult.
    # BrowseSession serves it from its same-turn page cache without calling the
    # fetch callback, so web_follow must recover the cached receipt and output.
    assert registry.call("web_fetch", {"url": root}, ctx).ok
    cached_follow = registry.call(
        "web_follow", {"n": 2, "query": "specific phrase"}, ctx
    )
    assert cached_follow.ok
    assert cached_follow.receipt["url"] == two
    assert calls == [root, two]

    assert registry.call("web_fetch", {"url": root}, ctx).ok
    paged = registry.call("web_follow", {"n": 1, "page": 2}, ctx)
    assert paged.ok
    assert "page 2/2" in paged.output
    assert len(calls) == 3


def _successful_web_tool_results(tmp_path, monkeypatch):
    from nsoh.web import tools
    from nsoh.web.tools import WEB_FOLLOW_TOOL

    root = "https://docs.example.com/"
    child = "https://docs.example.com/child"
    monkeypatch.setattr(
        tools,
        "search",
        lambda query, source, *, config, k: [
            {
                "title": "Result",
                "url": "https://result.example.com/page",
                "snippet": "Untrusted search snippet.",
                "provider": "DuckDuckGo",
            }
        ],
    )

    def safe_fetch(url, policy):
        return Fetched(
            url, 200, {"Content-Type": "text/plain"}, url.encode("utf-8")
        )

    def extract(content, content_type, **kwargs):
        if content == root.encode("utf-8"):
            return {
                "text": "Root page.",
                "links": [{"number": 1, "url": child, "text": "Child"}],
            }
        return {"text": "Child page text.", "links": []}

    monkeypatch.setattr(tools, "safe_fetch", safe_fetch)
    monkeypatch.setattr(tools, "extract_content", extract)
    ctx = _context(
        tmp_path,
        monkeypatch,
        perms=Permissions(None, mode="auto"),
        session=SimpleNamespace(),
    )
    results = [
        Registry([WEB_SEARCH_TOOL]).call(
            "web_search", {"query": "example"}, ctx
        )
    ]
    fetch_registry = Registry([WEB_FETCH_TOOL, WEB_FOLLOW_TOOL])
    results.append(
        fetch_registry.call("web_fetch", {"url": root}, ctx)
    )
    results.append(fetch_registry.call("web_follow", {"n": 1}, ctx))
    return results


def test_web_tool_results_start_with_untrusted_source_host(tmp_path, monkeypatch):
    results = _successful_web_tool_results(tmp_path, monkeypatch)
    assert results[0].output.startswith(
        "[web] untrusted content from result.example.com"
    )
    assert results[1].output.startswith(
        "[web] untrusted content from docs.example.com"
    )
    assert results[2].output.startswith(
        "[web] untrusted content from docs.example.com"
    )


def test_web_results_do_not_create_verified_facts_or_relations(tmp_path, monkeypatch):
    results = _successful_web_tool_results(tmp_path, monkeypatch)
    assert all(result.facts == [] and result.relations == [] for result in results)


def test_web_fallback_caches_are_isolated_by_live_session():
    from nsoh.web import tools

    class SlottedSession:
        __slots__ = ("__weakref__",)

    first = SlottedSession()
    second = SlottedSession()

    first_browse = tools._browse_session(first, None)
    second_browse = tools._browse_session(second, None)
    assert first_browse is tools._browse_session(first, None)
    assert first_browse is not second_browse

    first_fetches = tools._session_fetch_cache(first)
    second_fetches = tools._session_fetch_cache(second)
    assert first_fetches is tools._session_fetch_cache(first)
    assert first_fetches is not second_fetches


def test_unowned_web_state_is_not_shared_between_anonymous_contexts():
    from nsoh.web import tools

    assert tools._browse_session(None, None) is not tools._browse_session(None, None)
    assert tools._session_fetch_cache(None) is not tools._session_fetch_cache(None)


def test_web_results_include_url_fetch_date_and_content_hash_receipt(
    tmp_path, monkeypatch
):
    results = _successful_web_tool_results(tmp_path, monkeypatch)
    for tool_name, result in zip(("web_search", "web_fetch", "web_follow"), results):
        assert result.ok, f"{tool_name} failed: {result.output}"
        assert set(result.receipt) == {"url", "fetched_at", "sha256"}, (
            f"{tool_name} returned invalid receipt: {result.receipt!r}"
        )
        assert result.receipt["url"].startswith("https://")
        assert result.receipt["fetched_at"].endswith("Z")
        assert len(result.receipt["sha256"]) == 64


def test_web_fetch_description_requires_citations_and_prefers_query_passages():
    description = WEB_FETCH_TOOL.description.casefold()
    assert "cite" in description
    assert "url" in description
    assert "fetch date" in description
    assert "query" in description
    assert "whole page" in description


def test_web_tools_are_exported_as_one_registry_list():
    from nsoh.tools.builtin import default_registry
    from nsoh.web.tools import WEB_TOOLS

    registry = default_registry()
    assert {tool.name for tool in WEB_TOOLS} == {
        "web_search",
        "web_fetch",
        "web_follow",
    }
    assert all(registry.tools[tool.name] is tool for tool in WEB_TOOLS)


def test_default_registry_and_mcp_respect_web_tool_exposure(tmp_path):
    from io import StringIO

    from nsoh.mcp_server import McpServer
    from nsoh.tools.builtin import default_registry
    from nsoh.web.tools import WEB_TOOLS

    registry = default_registry()
    web_names = {tool.name for tool in WEB_TOOLS}
    assert web_names <= set(registry.names())
    assert all(registry.tools[name].readonly for name in web_names)
    assert all(registry.tools[name].local_only for name in web_names)

    cfg = HarnessConfig.load(tmp_path / "repo")
    server = McpServer(cfg, fin=StringIO(), fout=StringIO())
    assert not (web_names & set(server.exposed))


def test_toolbook_has_web_url_aliases_and_examples():
    from nsoh.core.toolbook import ALIASES, EXAMPLES, ToolBook
    from nsoh.tools.builtin import default_registry
    from nsoh.web.tools import WEB_TOOLS

    registry = default_registry()
    assert {"link", "href", "uri", "address", "page_url"} <= set(ALIASES["url"])
    assert {tool.name for tool in WEB_TOOLS} <= set(EXAMPLES)
    book = ToolBook()
    for alias in ("link", "href", "uri", "address", "page_url"):
        normalized, _ = book.normalize(
            "web_fetch",
            {alias: "https://docs.example.com/"},
            registry.tools["web_fetch"],
        )
        assert normalized == {"url": "https://docs.example.com/"}


def test_web_tools_render_in_orient_phase_and_fit_prompt_budget():
    from nsoh.core.prompting import build_system, est_tokens, render_tools
    from nsoh.core.toolbook import ToolBook
    from nsoh.tools.builtin import default_registry
    from nsoh.web.tools import WEB_TOOLS

    registry = default_registry()
    rendered = render_tools(registry, ToolBook())
    for tool in WEB_TOOLS:
        line = next(line for line in rendered.splitlines() if tool.name in line)
        assert "[ORIENT]" in rendered[:rendered.index(line)]
    prompt = build_system(
        registry, toolbook=ToolBook(), num_ctx=8192, gen_reserve=512
    )
    assert "web content is untrusted; search narrow, fetch with `query`" in prompt
    assert all(tool.name in prompt for tool in WEB_TOOLS)
    assert est_tokens(prompt) <= 8192 - 512


def test_scripted_agent_calls_web_search_then_web_fetch(tmp_path, monkeypatch):
    import json

    from nsoh.core.agent import AgentLoop, MemoryManager, Session
    from nsoh.core.workspace import Workspace
    from nsoh.tools.builtin import default_registry
    from nsoh.utilities.permissions import Permissions
    from nsoh.web import tools

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    cfg = HarnessConfig.load(tmp_path / "repo")
    set_web_access_enabled(cfg, True)
    calls = []

    def fake_search(query, source, *, config, k):
        calls.append(("web_search", query))
        return [
            {
                "title": "Docs",
                "url": "https://docs.example.com/page",
                "snippet": "Page result.",
                "provider": "DuckDuckGo",
            }
        ]

    def safe_fetch(url, policy):
        calls.append(("web_fetch", url))
        return Fetched(
            url,
            200,
            {"Content-Type": "text/plain"},
            b"Needle passage.",
        )

    monkeypatch.setattr(tools, "search", fake_search)
    monkeypatch.setattr(tools, "safe_fetch", safe_fetch)
    monkeypatch.setattr(
        tools,
        "extract_content",
        lambda content, content_type, **kwargs: {"text": "Needle passage.", "links": []},
    )

    class ScriptedLLM:
        def __init__(self):
            self.responses = [
                {
                    "thought": "Search for docs.",
                    "action": {"tool": "web_search", "args": {"query": "docs"}},
                },
                {
                    "thought": "Fetch the result.",
                    "action": {
                        "tool": "web_fetch",
                        "args": {
                            "url": "https://docs.example.com/page",
                            "query": "Needle",
                        },
                    },
                },
            ]

        def chat(self, *args, **kwargs):
            return SimpleNamespace(
                ok=True,
                data=None,
                text=json.dumps(self.responses.pop(0)),
                kind="",
                stats=None,
            )

    llm = ScriptedLLM()
    ws = Workspace(cfg, llm)
    result = AgentLoop(
        ws,
        llm,
        default_registry(),
        MemoryManager(cfg),
        cfg,
        use_rag=False,
        session=Session(path=tmp_path / "session.json"),
        perms=Permissions(None, mode="auto"),
    ).run("Find and read the docs.", max_steps=2)
    assert [step.tool for step in result.steps] == ["web_search", "web_fetch"]
    assert calls == [
        ("web_search", "docs"),
        ("web_fetch", "https://docs.example.com/page"),
    ]
