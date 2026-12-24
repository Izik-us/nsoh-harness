"""Per-run browsing state, paging, deduplication, and passage ranking."""

import re
from dataclasses import dataclass, field

from nsoh.retrieval.bm25 import BM25
from nsoh.web.policy import normalize_url

_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)


def _tokens(text: str) -> list[str]:
    return [token.casefold() for token in _TOKEN.findall(text)]


@dataclass
class BrowseSession:
    max_fetches_per_turn: int = 12
    page_chars: int = 6000
    history: list[str] = field(default_factory=list)
    current_page: dict | None = None
    _pages: dict[str, dict] = field(default_factory=dict)

    @property
    def fetch_count(self) -> int:
        return len(self.history)

    def fetch(self, url: str, fetcher) -> dict:
        """Fetch an explicitly requested URL once per run and retain its full page."""
        key = normalize_url(url)
        if key in self._pages:
            page = dict(self._pages[key])
            page.update(cache="same-turn cache", message="URL already fetched this turn; answered from cache.")
            self.current_page = self._pages[key]
            return page
        if self.fetch_count >= self.max_fetches_per_turn:
            raise ValueError(
                f"web_max_fetches_per_turn limit reached ({self.max_fetches_per_turn})"
            )
        result = fetcher(key)
        if not isinstance(result, dict) or not result.get("text"):
            raise ValueError("web fetch returned no page content")
        page = {
            **result,
            "url": key,
            "links": list(result.get("links") or []),
            "text": result["text"],
        }
        self._pages[key] = page
        self.history.append(key)
        self.current_page = page
        return dict(page)

    def page(self, number: int) -> dict:
        if self.current_page is None:
            raise ValueError("no web page has been fetched in this session")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise ValueError("page must be a whole number of at least 1")
        text = self.current_page["text"]
        start = (number - 1) * self.page_chars
        if start >= len(text):
            raise ValueError(f"page {number} is outside the fetched page")
        return {
            "url": self.current_page["url"],
            "page": number,
            "pages": max(1, (len(text) + self.page_chars - 1) // self.page_chars),
            "text": text[start:start + self.page_chars],
            "links": self.current_page["links"] if number == 1 else [],
            "cache": "same-turn cache",
        }

    def search_passages(self, query: str, *, k: int = 5) -> list[dict]:
        if self.current_page is None:
            raise ValueError("no web page has been fetched in this session")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must contain search terms")
        if isinstance(k, bool) or not isinstance(k, int) or k < 1:
            raise ValueError("k must be a positive whole number")

        passages, offset = [], 0
        for paragraph in re.split(r"\n\s*\n", self.current_page["text"]):
            paragraph = paragraph.strip()
            if not paragraph:
                continue
            chunks = [
                paragraph[start:start + 700]
                for start in range(0, len(paragraph), 700)
            ]
            for chunk in chunks:
                page_number = offset // self.page_chars + 1
                passages.append({"page": page_number, "text": chunk})
                offset += len(chunk) + 2
        docs = {str(index): _tokens(item["text"]) for index, item in enumerate(passages)}
        ranked = BM25(docs).search(_tokens(query), k=min(5, k))
        return [
            {**passages[int(index)], "score": score}
            for index, score in ranked
        ]

    def follow(self, number: int, fetcher) -> dict:
        if self.current_page is None:
            raise ValueError("no web page has been fetched in this session")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise ValueError("link number must be a whole number of at least 1")
        links = self.current_page["links"]
        link = next((item for item in links if item.get("number") == number), None)
        if link is None:
            raise ValueError(f"link [{number}] is not in the current page's link table")
        return self.fetch(link["url"], fetcher)
