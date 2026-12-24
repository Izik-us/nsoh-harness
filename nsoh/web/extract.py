"""HTML extraction that preserves useful structure while removing unsafe noise."""

import json
import re
import shutil
import subprocess
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlsplit

_DROP_TAGS = {
    "script", "style", "nav", "footer", "aside", "form", "svg", "iframe",
    "noscript", "template",
}
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
_BLOCK_TAGS = {
    "article", "blockquote", "br", "dd", "div", "dl", "dt", "h1", "h2",
    "h3", "h4", "h5", "h6", "hr", "li", "main", "ol", "p", "pre",
    "section", "table", "ul",
}
_HIDDEN_STYLE = re.compile(r"(?:^|;)\s*display\s*:\s*none(?:\s*!important)?\s*(?:;|$)", re.IGNORECASE)


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list["_Node | str"] = field(default_factory=list)


class _TreeParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("#document")
        self.stack = [self.root]
        self.script_chars = 0

    def handle_starttag(self, tag, attrs):
        node = _Node(tag.casefold(), {key.casefold(): value or "" for key, value in attrs})
        self.stack[-1].children.append(node)
        if node.tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = _Node(tag.casefold(), {key.casefold(): value or "" for key, value in attrs})
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        tag = tag.casefold()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if any(node.tag == "script" for node in self.stack):
            self.script_chars += len(data)
        self.stack[-1].children.append(data)


def _dropped(node: _Node) -> bool:
    if node.tag in _DROP_TAGS or "hidden" in node.attrs:
        return True
    if node.attrs.get("aria-hidden", "").strip().casefold() == "true":
        return True
    return bool(_HIDDEN_STYLE.search(node.attrs.get("style", "")))


def _clean_invisible(text: str) -> str:
    return "".join(char for char in text if unicodedata.category(char) != "Cf")


def _raw_text(node: _Node) -> str:
    pieces = []
    for child in node.children:
        if isinstance(child, str):
            pieces.append(child)
        elif not _dropped(child):
            pieces.append(_raw_text(child))
    return _clean_invisible("".join(pieces))


def _inline_text(node: _Node, base_url: str = "", link_numbers=None) -> str:
    pieces = []
    for child in node.children:
        if isinstance(child, str):
            pieces.append(child)
        elif not _dropped(child):
            text = _inline_text(child, base_url, link_numbers)
            pieces.append(f"`{text}`" if child.tag == "code" else text)
    text = " ".join(_clean_invisible("".join(pieces)).split())
    if node.tag == "a" and link_numbers is not None:
        number = link_numbers.get(_link_url(node.attrs.get("href", ""), base_url))
        if number is not None:
            text = f"{text} [{number}]"
    return text


def _link_url(href: str, base_url: str) -> str | None:
    href = href.strip()
    if not href or href.startswith("#"):
        return None
    resolved = urljoin(base_url, href)
    parsed = urlsplit(resolved)
    if parsed.scheme.casefold() in {"javascript", "mailto"}:
        return None
    if not parsed.scheme or not parsed.netloc:
        return None
    return urldefrag(resolved).url


def _collect_links(node: _Node, base_url: str) -> tuple[dict[str, int], list[tuple[int, str, str]]]:
    link_numbers: dict[str, int] = {}
    table: list[tuple[int, str, str]] = []
    for candidate in _walk(node):
        if candidate.tag != "a":
            continue
        url = _link_url(candidate.attrs.get("href", ""), base_url)
        if url is None:
            continue
        number = link_numbers.get(url)
        if number is None:
            number = len(link_numbers) + 1
            link_numbers[url] = number
            table.append((number, url, _inline_text(candidate)))
    return link_numbers, table


def _walk(node: _Node):
    yield node
    for child in node.children:
        if isinstance(child, _Node) and not _dropped(child):
            yield from _walk(child)


def _visible_text(node: _Node) -> str:
    if _dropped(node):
        return ""
    if node.tag == "pre":
        return _raw_text(node)
    text = " ".join(
        _visible_text(child) if isinstance(child, _Node) else _clean_invisible(child)
        for child in node.children
    )
    return " ".join(text.split())


def _select_content(root: _Node) -> _Node:
    nodes = [node for node in _walk(root) if not _dropped(node)]
    for tag in ("main", "article"):
        match = next((node for node in nodes if node.tag == tag), None)
        if match is not None:
            return match
    role_main = next((node for node in nodes if node.attrs.get("role", "").casefold() == "main"), None)
    if role_main is not None:
        return role_main
    blocks = [node for node in nodes if node.tag in {"body", "div", "section", "article"}]
    if not blocks:
        return root
    return max(
        blocks,
        key=lambda node: (
            len(_visible_text(node)) / (1 + sum(1 for child in _walk(node) if child is not node)),
            len(_visible_text(node)),
        ),
    )


def _table_rows(node: _Node) -> list[_Node]:
    return [child for child in _walk(node) if child.tag == "tr" and not _dropped(child)]


def _render_table(node: _Node, base_url: str, link_numbers) -> list[str]:
    rows = []
    for row in _table_rows(node):
        cells = [
            _inline_text(cell, base_url, link_numbers)
            for cell in row.children
            if isinstance(cell, _Node) and cell.tag in {"th", "td"} and not _dropped(cell)
        ]
        if cells:
            rows.append(" | ".join(cells))
    return rows


def _render_node(node: _Node, base_url: str = "", link_numbers=None) -> list[str]:
    if _dropped(node):
        return []
    if node.tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
        heading = _inline_text(node, base_url, link_numbers)
        return [f"{'#' * int(node.tag[1])} {heading}"] if heading else []
    if node.tag == "pre":
        code = _raw_text(node).strip("\n")
        return [code] if code else []
    if node.tag == "table":
        return _render_table(node, base_url, link_numbers)
    if node.tag == "li":
        text = _inline_text(node, base_url, link_numbers)
        return [f"- {text}"] if text else []
    if node.tag == "code":
        text = _inline_text(node, base_url, link_numbers)
        return [f"`{text}`"] if text else []
    if node.tag not in _BLOCK_TAGS:
        text = _inline_text(node, base_url, link_numbers)
        return [text] if text else []
    lines, inline = [], []

    def flush():
        text = " ".join(_clean_invisible("".join(inline)).split())
        if text:
            lines.append(text)
        inline.clear()

    for child in node.children:
        if isinstance(child, str):
            inline.append(child)
        elif _dropped(child):
            continue
        elif child.tag in _BLOCK_TAGS:
            flush()
            lines.extend(_render_node(child, base_url, link_numbers))
        else:
            inline.append(
                f"`{_inline_text(child, base_url, link_numbers)}`"
                if child.tag == "code"
                else _inline_text(child, base_url, link_numbers)
            )
    flush()
    return lines


def extract_html(html: str, *, base_url: str = "") -> str:
    """Extract readable, structurally useful text from an HTML document."""
    parser = _TreeParser()
    parser.feed(html)
    parser.close()
    content = _select_content(parser.root)
    visible = _visible_text(content)
    if len(visible.strip()) < 30 and parser.script_chars >= 1000:
        raise ValueError(
            "JavaScript-rendered page detected; use a browser to render it, then fetch the rendered content."
        )
    link_numbers, links = _collect_links(content, base_url)
    lines = _render_node(content, base_url, link_numbers)
    if links:
        lines.extend(("", "Links:"))
        lines.extend(f"[{number}] {url} | {anchor}" for number, url, anchor in links)
    return "\n\n".join(line for line in lines if line.strip())


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].casefold()


def _xml_item_text(item: ET.Element) -> str:
    fields = []
    for child in item.iter():
        if child is item:
            continue
        name = _xml_local_name(child.tag)
        value = " ".join("".join(child.itertext()).split())
        if name == "link":
            value = value or child.attrib.get("href", "")
        if (
            name in {"title", "link", "description", "summary", "content", "published", "pubdate"}
            and value
            and value not in fields
        ):
            fields.append(value)
    if not fields:
        return " ".join("".join(item.itertext()).split())
    return " | ".join(fields)


def _extract_xml(body: bytes) -> str:
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise ValueError(f"invalid XML web response: {exc}") from exc
    items = [
        node for node in root.iter()
        if node is not root and _xml_local_name(node.tag) in {"item", "entry"}
    ]
    if not items:
        items = [root]
    return "\n".join(text for item in items if (text := _xml_item_text(item)))


def _clip(text: str, max_chars: int) -> str:
    if max_chars < 10:
        raise ValueError("max_chars must be at least 10")
    if len(text) <= max_chars:
        return text
    marker = "\n[clipped]"
    return text[:max_chars - len(marker)] + marker


def extract_content(
    body: bytes,
    content_type: str,
    *,
    base_url: str = "",
    max_chars: int = 12000,
) -> str:
    """Convert supported web content types into clean, bounded text."""
    media_type = content_type.split(";", 1)[0].strip().casefold()
    if media_type in {"text/html", "application/xhtml+xml"}:
        return _clip(extract_html(body.decode("utf-8", "replace"), base_url=base_url), max_chars)
    if media_type in {"application/json", "text/json"} or media_type.endswith("+json"):
        try:
            parsed = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid JSON web response: {exc}") from exc
        return _clip(json.dumps(parsed, ensure_ascii=False, indent=2), max_chars)
    if media_type in {"application/xml", "text/xml", "application/rss+xml", "application/atom+xml"} or media_type.endswith("+xml"):
        return _clip(_extract_xml(body), max_chars)
    if media_type in {"text/markdown", "text/x-markdown", "text/plain"}:
        return body.decode("utf-8", "replace")
    if media_type == "application/pdf":
        executable = shutil.which("pdftotext")
        if executable is None:
            return "PDF text extraction unavailable: pdftotext is not installed on PATH."
        result = subprocess.run(
            [executable, "-", "-"],
            input=body,
            capture_output=True,
            check=False,
            timeout=20,
        )
        if result.returncode:
            detail = result.stderr.decode("utf-8", "replace").strip()
            raise ValueError(f"pdftotext failed with exit code {result.returncode}: {detail}")
        return _clip(result.stdout.decode("utf-8", "replace"), max_chars)
    return (
        f"Binary content: {media_type or 'unknown content type'}, "
        f"{len(body)} bytes, URL {base_url or '(unknown)'}."
    )
               