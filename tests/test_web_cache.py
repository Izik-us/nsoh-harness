import sqlite3

from nsoh.web.cache import WebCache


def test_cache_key_uses_normalized_url(tmp_path):
    cache = WebCache(tmp_path, clock=lambda: 10.0)
    cache.put(
        "https://example.test/docs?utm_source=mail#install",
        "text/html",
        "clean docs",
    )
    assert cache.get("https://example.test/docs")["text"] == "clean docs"
    assert cache.get("https://example.test/docs?utm_source=mail#install")["text"] == "clean docs"


def test_cache_uses_one_hour_for_html_and_twenty_four_hours_otherwise(tmp_path):
    now = [100.0]
    cache = WebCache(tmp_path, clock=lambda: now[0])
    cache.put("https://example.test/page", "text/html", "html")
    cache.put("https://example.test/api", "application/json", "{}")

    now[0] += 3601
    assert cache.get("https://example.test/page") is None
    assert cache.get("https://example.test/api")["text"] == "{}"

    now[0] += 24 * 60 * 60
    assert cache.get("https://example.test/api") is None


def test_cache_returns_etag_and_last_modified_revalidation_headers(tmp_path):
    cache = WebCache(tmp_path, clock=lambda: 100.0)
    cache.put(
        "https://example.test/api",
        "application/json",
        '{"ok": true}',
        etag='"v1"',
        last_modified="Wed, 21 Oct 2015 07:28:00 GMT",
    )
    assert cache.revalidation_headers("https://example.test/api") == {
        "If-None-Match": '"v1"',
        "If-Modified-Since": "Wed, 21 Oct 2015 07:28:00 GMT",
    }


def test_cache_serves_stale_content_after_304_and_refreshes_ttl(tmp_path):
    now = [0.0]
    cache = WebCache(tmp_path, clock=lambda: now[0])
    cache.put(
        "https://example.test/page",
        "text/html",
        "clean text",
        links=[{"number": 1, "url": "https://example.test/next", "text": "next"}],
        metadata={"status": 200},
    )
    now[0] = 3601
    assert cache.get("https://example.test/page") is None
    cached = cache.serve_304("https://example.test/page")
    assert cached["text"] == "clean text"
    assert cached["links"][0]["url"] == "https://example.test/next"
    now[0] += 3599
    assert cache.get("https://example.test/page")["text"] == "clean text"


def test_cache_stores_clean_content_links_metadata_only(tmp_path):
    cache = WebCache(tmp_path, clock=lambda: 20.0)
    cache.put(
        "https://example.test/page",
        "text/html",
        "clean text",
        links=[{"url": "https://example.test/next", "text": "next"}],
        metadata={
            "title": "Docs",
            "headers": {"Cookie": "metadata-secret=never"},
            "set-cookie": "metadata-secret=never",
        },
        etag='"safe"',
        headers={"Cookie": "secret=never", "Authorization": "Bearer never"},
    )
    database = tmp_path / "web_cache.db"
    assert database.exists()
    with sqlite3.connect(database) as connection:
        rows = connection.execute("SELECT * FROM web_cache").fetchall()
    stored = repr(rows)
    assert "clean text" in stored
    assert "https://example.test/next" in stored
    assert "Docs" in stored
    assert "Cookie" not in stored
    assert "Authorization" not in stored
    assert "secret=never" not in stored
    assert "metadata-secret=never" not in stored
    assert "Bearer never" not in stored
