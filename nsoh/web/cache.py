"""SQLite-backed cache for cleaned web content and revalidation metadata."""

import json
import sqlite3
import time
from pathlib import Path

from nsoh.web.policy import normalize_url

HTML_TTL = 60 * 60
OTHER_TTL = 24 * 60 * 60
_SENSITIVE_METADATA_KEYS = {
    "cookie", "cookies", "set_cookie", "authorization", "proxy_authorization",
    "request_headers", "headers",
}


def _safe_metadata(value):
    if isinstance(value, dict):
        return {
            str(key): _safe_metadata(item)
            for key, item in value.items()
            if str(key).casefold().replace("-", "_") not in _SENSITIVE_METADATA_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_safe_metadata(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


class WebCache:
    def __init__(self, state_dir: Path, *, clock=time.time):
        self.path = Path(state_dir) / "web_cache.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS web_cache (
                    url TEXT PRIMARY KEY,
                    content_type TEXT NOT NULL,
                    text TEXT NOT NULL,
                    links_json TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    etag TEXT,
                    last_modified TEXT,
                    fetched_at REAL NOT NULL,
                    ttl REAL NOT NULL
                )
                """
            )

    def _connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def _key(url: str) -> str:
        return normalize_url(url)

    def put(
        self,
        url: str,
        content_type: str,
        text: str,
        *,
        links=(),
        metadata=None,
        etag: str | None = None,
        last_modified: str | None = None,
        headers=None,
    ) -> None:
        key = self._key(url)
        media_type = content_type.split(";", 1)[0].strip().casefold()
        ttl = HTML_TTL if media_type in {"text/html", "application/xhtml+xml"} else OTHER_TTL
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO web_cache
                    (url, content_type, text, links_json, metadata_json, etag,
                     last_modified, fetched_at, ttl)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    content_type=excluded.content_type,
                    text=excluded.text,
                    links_json=excluded.links_json,
                    metadata_json=excluded.metadata_json,
                    etag=excluded.etag,
                    last_modified=excluded.last_modified,
                    fetched_at=excluded.fetched_at,
                    ttl=excluded.ttl
                """,
                (
                    key,
                    media_type,
                    text,
                    json.dumps(list(links), ensure_ascii=False),
                    json.dumps(_safe_metadata(metadata or {}), ensure_ascii=False),
                    etag,
                    last_modified,
                    self._clock(),
                    ttl,
                ),
            )

    def _entry(self, url: str):
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT url, content_type, text, links_json, metadata_json, etag,
                       last_modified, fetched_at, ttl
                FROM web_cache WHERE url = ?
                """,
                (self._key(url),),
            ).fetchone()
        if row is None:
            return None
        return {
            "url": row[0],
            "content_type": row[1],
            "text": row[2],
            "links": json.loads(row[3]),
            "metadata": json.loads(row[4]),
            "etag": row[5],
            "last_modified": row[6],
            "fetched_at": row[7],
            "expires_at": row[7] + row[8],
        }

    def get_stale(self, url: str):
        return self._entry(url)

    def get(self, url: str):
        entry = self._entry(url)
        if entry is None or self._clock() >= entry["expires_at"]:
            return None
        return entry

    def revalidation_headers(self, url: str) -> dict[str, str]:
        entry = self._entry(url)
        if entry is None:
            return {}
        headers = {}
        if entry["etag"]:
            headers["If-None-Match"] = entry["etag"]
        if entry["last_modified"]:
            headers["If-Modified-Since"] = entry["last_modified"]
        return headers

    def serve_304(self, url: str):
        entry = self._entry(url)
        if entry is None:
            raise KeyError(f"no cached response exists for {self._key(url)}")
        now = self._clock()
        with self._connect() as connection:
            connection.execute(
                "UPDATE web_cache SET fetched_at = ? WHERE url = ?",
                (now, entry["url"]),
            )
        entry["fetched_at"] = now
        entry["expires_at"] = now + (
            HTML_TTL if entry["content_type"] in {"text/html", "application/xhtml+xml"} else OTHER_TTL
        )
        return entry
