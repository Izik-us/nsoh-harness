import pytest

from nsoh.web.browse import BrowseSession


def _page(text, links=()):
    return {"text": text, "links": list(links), "status": 200}


def test_browse_session_tracks_history_current_page_and_numbered_links():
    browser = BrowseSession()
    calls = []

    def fetch(url):
        calls.append(url)
        return _page("First page", [{"number": 1, "url": "https://example.test/next", "text": "next"}])

    result = browser.fetch("https://example.test/start", fetch)
    assert result["text"] == "First page"
    assert browser.current_page["url"] == "https://example.test/start"
    assert browser.current_page["links"][0]["number"] == 1
    assert browser.history == ["https://example.test/start"]
    assert calls == ["https://example.test/start"]


def test_browse_session_pages_full_content():
    browser = BrowseSession(page_chars=20)
    browser.fetch("https://example.test/page", lambda url: _page("0123456789" * 5))

    assert browser.page(1)["text"] == "01234567890123456789"
    assert browser.page(2)["text"] == "01234567890123456789"
    assert browser.page(3)["text"] == "0123456789"
    with pytest.raises(ValueError, match="page"):
        browser.page(4)


def test_browse_session_ranks_top_five_bounded_passages_with_page_numbers():
    browser = BrowseSession(page_chars=200)
    text = (
        "Cooking recipes use salt and herbs.\n\n"
        "Python packaging uses wheels and metadata.\n\n"
        "Build a Python package wheel with pyproject metadata.\n\n"
        "Python package dependencies use metadata declarations.\n\n"
        "A release wheel contains package metadata.\n\n"
        "Python wheels are built from source distributions.\n\n"
        "Documentation describes package wheel metadata."
    )
    browser.fetch("https://example.test/packages", lambda url: _page(text))

    passages = browser.search_passages("python package wheel metadata")
    assert 1 <= len(passages) <= 5
    assert "Cooking recipes" not in "\n".join(item["text"] for item in passages)
    assert all(len(item["text"]) <= 700 for item in passages)
    assert all(isinstance(item["page"], int) and item["page"] >= 1 for item in passages)


def test_browse_session_enforces_default_fetch_budget_of_twelve():
    browser = BrowseSession()
    for index in range(12):
        browser.fetch(f"https://example.test/{index}", lambda url: _page(url))
    with pytest.raises(ValueError, match="web_max_fetches_per_turn"):
        browser.fetch("https://example.test/12", lambda url: _page(url))


def test_browse_session_never_fetches_same_url_twice_in_one_turn():
    browser = BrowseSession()
    calls = []

    def fetch(url):
        calls.append(url)
        return _page("saved clean page")

    first = browser.fetch("https://example.test/page?utm_source=one", fetch)
    second = browser.fetch("https://example.test/page#top", fetch)

    assert first["text"] == second["text"] == "saved clean page"
    assert second["cache"] == "same-turn cache"
    assert "already fetched this turn" in second["message"]
    assert calls == ["https://example.test/page"]
