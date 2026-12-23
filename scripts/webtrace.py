"""Requirement ledger for WEB_ACCESS_SPEC.md: every requirement of the spec as one row, so nothing can be silently dropped.

    python scripts/webtrace.py --write     (re)create WEB_TRACE.md if missing, merge statuses otherwise, refresh the
                                           locked constants inside tests/test_web_trace.py
    python scripts/webtrace.py --status    per-phase counts of DONE / TODO / BLOCKED rows
    python scripts/webtrace.py --next      print the exact next step (what the agent sees from the next_step test)

Pure stdlib. The agent must not edit this file: tests/test_web_trace.py pins its SHA-256.
"""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC, LEDGER, TESTFILE = ROOT / "WEB_ACCESS_SPEC.md", ROOT / "WEB_TRACE.md", ROOT / "tests" / "test_web_trace.py"
PROGRESS = ROOT / "WEB_PROGRESS.md"
PROTECTED = ["nsoh/isolation.py", "nsoh/sensitive.py", "nsoh/shell.py"]            # + every file in nsoh/verify and nsoh/patching
PHASES = [f"W{i}" for i in range(10)]
PREFIX = {"": "GOAL", "0": "HR", "1": "PP", "2": "TB", "3": "MOD", "3.1": "NET", "3.2": "EXT", "3.3": "SRC", "3.4": "PRM",
          "3.5": "GRD", "3.6": "INT", "4": "PHS", "5": "DOD"}
KIND = {"GOAL": "proc", "HR": "proc", "PP": "proc", "TB": "code", "MOD": "code", "NET": "code", "EXT": "code", "SRC": "code",
        "PRM": "code", "GRD": "code", "INT": "code", "PHS": "gate", "DOD": "proc"}
KIND_OVERRIDE = {"TB-08": "proc", "MOD-01": "proc", "INT-05": "doc", "DOD-05": "doc", "DOD-06": "doc", "PP-01": "doc", "PP-02": "doc", "PP-03": "doc", "PP-04": "doc"}
LABELS = re.compile(r"^(Behaviour contract:|Browsing state.*)$")                 # pure labels: not requirements
ABBR = ("e.g.", "i.e.", "vs.", "etc.")


def norm(text: str) -> str:
    return " ".join(text.split())


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha_file(path: Path) -> str:
    return sha(norm(path.read_text(encoding="utf-8", errors="replace")))


def split_sentences(text: str) -> list[str]:
    """Split at '. ' + capital outside `code spans`; never after an abbreviation."""
    out, start = [], 0
    for m in re.finditer(r"(?<=[.])\s+(?=[A-Z`*(])", text):
        head = text[start:m.start()]
        if head.endswith(ABBR) or text[:m.start()].count("`") % 2 or text[:m.start()].count("**") % 2:
            continue
        out.append(head)
        start = m.end()
    out.append(text[start:])
    return [s.strip() for s in out if s.strip()]


def parse_spec(spec_text: str) -> list[dict]:
    atoms, sec, cur, para = [], "", None, []

    def flush():
        nonlocal cur, para
        if cur:
            atoms.append(cur)
        cur = None
        if para:
            text = " ".join(x.strip() for x in para)
            is_requirement = not text.endswith(":") or "package" in text or "Provider chain" in text or "Specialised" in text
            if is_requirement and not LABELS.match(text):
                atoms.append({"sec": sec, "kind": "para", "text": text})
        para = []

    for i, ln in enumerate(spec_text.split("\n"), 1):
        if ln.startswith("# "):
            flush(); continue
        h = re.match(r"^#{2,3} ([0-9]+(?:\.[0-9]+)?)\.? (.*)", ln)
        if h:
            flush(); sec = h.group(1)
            paren = re.search(r"\((.*)\)\s*$", h.group(2))
            if sec == "0" and paren:
                atoms.append({"sec": "0", "kind": "para", "text": paren.group(1)})
            continue
        num, bul = re.match(r"^(\d+)\. (.*)", ln), re.match(r"^- (.*)", ln)
        if ln.startswith("|"):
            flush()
            if re.match(r"^\|[-| ]+\|$", ln) or re.match(r"^\| (tool|file|phase) \|", ln):
                continue
            atoms.append({"sec": sec, "kind": "tab", "text": ln.strip().strip("|").strip()})
        elif num or bul:
            flush(); cur = {"sec": sec, "kind": "item", "text": num.group(2) if num else bul.group(1)}
        elif ln.startswith(" ") and ln.strip():
            if cur: cur["text"] += " " + ln.strip()
        elif ln.strip():
            if cur: atoms.append(cur); cur = None
            para.append(ln)
        else:
            flush()
    flush()
    return atoms


def build_rows(spec_text: str) -> list[dict]:
    rows, count = [], {}
    for a in parse_spec(spec_text):
        pre = PREFIX[a["sec"]]
        parts = [a["text"]] if a["kind"] == "tab" or len(a["text"]) <= 230 else split_sentences(a["text"])
        for p in parts:
            count[pre] = count.get(pre, 0) + 1
            rid = f"{pre}-{count[pre]:02d}"
            rows.append({"id": rid, "sec": a["sec"] or "intro", "text": p, "kind": KIND_OVERRIDE.get(rid, KIND[pre]), "due": due(rid, a["sec"])})
    return rows


# Phase by which a row must be DONE. Keyed by ID; the default is per section. Printed by --write when a row falls to a default.
DUE_BY_ID = {
    "MOD-01": "W1", "MOD-02": "W2", "MOD-03": "W3", "MOD-04": "W4", "MOD-05": "W5", "MOD-06": "W4", "MOD-07": "W1", "MOD-08": "W7",
    "NET-01": "W1", "NET-02": "W2", "NET-03": "W2", "NET-04": "W2", "NET-05": "W2", "NET-06": "W2", "NET-07": "W2",
    "NET-08": "W2", "NET-09": "W2", "NET-10": "W5", "NET-11": "W2", "NET-12": "W3", "NET-13": "W4",
    "GRD-01": "W1", "GRD-02": "W1", "GRD-04": "W3", "GRD-07": "W4",
    "TB-07": "W4", "TB-12": "W4", "INT-04": "W8", "INT-05": "W9",
    "PP-05": "W9", "PP-06": "W9", "PP-07": "W9",
}
DUE_BY_SECTION = {"": "W9", "0": "W9", "1": "W0", "2": "W7", "3": "W7", "3.1": "W2", "3.2": "W3", "3.3": "W5", "3.4": "W6", "3.5": "W7",
                  "3.6": "W7", "4": "W0", "5": "W9"}


def due(rid: str, sec: str) -> str:
    if rid.startswith("PHS-"):
        return f"W{int(rid[4:]) - 1}"
    return DUE_BY_ID.get(rid, DUE_BY_SECTION[sec])


def clauses(text: str) -> list[str]:
    """Top-level `;` clauses (not inside parentheses, quotes or `code`) of a prose requirement; table rows have none."""
    if " | " in text:
        return []
    parts, depth, quote, tick, start = [], 0, False, False, 0
    for i, ch in enumerate(text):
        if ch == "`":
            tick = not tick
        elif tick:
            continue
        elif ch == '"':
            quote = not quote
        elif quote:
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == ";" and depth == 0 and text[i + 1:i + 2] == " ":
            parts.append(text[start:i + 1].strip())
            start = i + 2
    parts.append(text[start:].strip())
    parts = [p for p in parts if p]
    return parts if len(parts) >= 2 and all(len(p) >= 12 for p in parts) else []



# ---------------------------------------------------------------------------------------------------------------- steps
# The exact order of work. One step = one message to the agent = one harness plan (read -> change -> verify).
# read entries: "sym:<path>::<symbol>" -> read_symbol(symbol=...), "file:<path>" -> read_file(path=...). All paths are repo-relative.
def _ids(prefix: str, lo: int, hi: int) -> list[str]:
    return [f"{prefix}-{n:02d}" for n in range(lo, hi + 1)]


def _step(sid, phase, title, rows, spec, read, edit, test, how):
    return {"id": sid, "phase": phase, "title": title, "rows": rows, "spec": spec, "read": read, "edit": edit, "test": test, "how": how}


GATE_NOTE = ("run the phase gate: (1) run_tests(paths=[\"tests/test_web_trace.py\"]); (2) shell: `NSOH_TRACE_PHASE={ph} python -m pytest "
             "tests/test_web_trace.py -q -p no:cacheprovider`; (3) run_tests(paths=[\"tests\"]) and compare with the Baseline in WEB_PROGRESS.md; "
             "(4) only if all three pass, set the gate row to DONE with `gate={ph}`; (5) remember(note=\"WEB {ph} done: ...\"); (6) print "
             "`PHASE {ph} COMPLETE. Run /apply, then tell me to continue.`")
PLAN_FILES = ("nsoh/web/__init__.py, nsoh/web/policy.py, nsoh/web/net.py, nsoh/web/extract.py, nsoh/web/cache.py, nsoh/web/browse.py, "
              "nsoh/web/search.py, nsoh/web/tools.py, tests/test_web_policy.py, tests/test_web_net.py, tests/test_web_extract.py, "
              "tests/test_web_cache.py, tests/test_web_browse.py, tests/test_web_search.py, tests/test_web_permissions.py, "
              "tests/test_web_tools.py, tests/test_web_cli.py, tests/test_web_check.py, tests/fixtures/web/ (HTML/JSON/XML fixtures), "
              "nsoh/permissions.py, nsoh/config.py, nsoh/tools/builtin.py, nsoh/toolbook.py, nsoh/prompting.py, nsoh/repl.py, nsoh/cli.py, README.md")
LOCAL_SERVER = ["sym:tests/test_telemetry_models.py::H", "sym:tests/test_telemetry_models.py::server"]
PERM_READ = ["sym:nsoh/permissions.py::Permissions.decide", "sym:nsoh/permissions.py::Permissions.authorize", "sym:nsoh/permissions.py::_spec_match",
             "file:tests/test_fix_g1_permissions.py"]
TOOL_READ = ["sym:nsoh/tools/registry.py::Tool", "sym:nsoh/tools/registry.py::ToolResult", "sym:nsoh/tools/registry.py::ToolContext",
             "sym:nsoh/tools/builtin.py::run_tests", "sym:nsoh/tools/builtin.py::default_registry"]

STEPS = [
    # ---- W0
    _step("S01", "W0", "Baseline: run the whole suite ONCE and record it", ["PP-01", "PP-02"], ["4"],
          ["file:WEB_PROGRESS.md"], ["WEB_PROGRESS.md"], [],
          ["1) read_file WEB_PROGRESS.md.",
           "2) run_tests(paths=[\"tests\"]) ONE time (about 5 minutes). Do not run it again and do not fix failures.",
           "3) Under `## Baseline` in WEB_PROGRESS.md write the counts exactly as pytest printed them (for example `748 passed, 14 skipped, 0 failed`) and one line per failing test id (or `no failures`).",
           "4) Under `## Progress` add: `- [W0] S01: baseline recorded | files: WEB_PROGRESS.md | tests: run_tests(tests) | status: done`."]),
    _step("S02", "W0", "Recon of the integration points, then the file plan and decisions", ["PP-03", "PP-04"], ["3", "4"],
          ["sym:nsoh/tools/registry.py::Tool", "sym:nsoh/tools/registry.py::Registry.call", "sym:nsoh/tools/registry.py::ToolContext",
           "sym:nsoh/tools/builtin.py::run_tests", "sym:nsoh/permissions.py::Permissions.decide", "sym:nsoh/permissions.py::Permissions.authorize",
           "sym:nsoh/config.py::HarnessConfig", "sym:nsoh/config.py::user_config_dir", "sym:nsoh/prompting.py::render_tools",
           "sym:nsoh/prompting.py::tool_output_note", "file:nsoh/toolbook.py", "sym:nsoh/session.py::Session", "sym:nsoh/retrieval/bm25.py::BM25",
           "sym:nsoh/repl.py::Repl.cmd_allow", "sym:nsoh/repl.py::Repl.cmd_mode"],
          ["WEB_PROGRESS.md"], [],
          ["1) Read every item in READ (the `PHASES` list is near line 100 of nsoh/prompting.py).",
           "2) Under `## File plan` write one line per file, with EXACTLY these paths: " + PLAN_FILES + ".",
           "3) Under `## Decisions` write: `Search providers: SearXNG (if web_searx_url is set), Brave API (if NSOH_BRAVE_API_KEY is set), DuckDuckGo HTML; plus the specialised sources of spec 3.3. No Google, no Bing.`",
           "4) Under `## Next step` write `S03`. Add the `## Progress` line for S02."]),
    _step("S03", "W0", "Gate W0", ["PHS-01"], ["4"], ["file:WEB_PROGRESS.md"], ["WEB_PROGRESS.md"], [], [GATE_NOTE.format(ph="W0")]),
    # ---- W1
    _step("S04", "W1", "Package and URL rules (schemes, userinfo, IDN, length, fragments, tracking params)", ["MOD-01", "NET-01"], ["3", "3.1"],
          [], ["nsoh/web/__init__.py", "nsoh/web/policy.py", "tests/test_web_policy.py"], ["tests/test_web_policy.py"],
          ["1) Create tests/test_web_policy.py FIRST with one test per clause of NET-01: http/https only (ftp:, file:, gopher:, javascript: refused); userinfo refused; non-ASCII host shown as Unicode AND punycode; URL length 2000 accepted and 2001 refused; fragment stripped; utm_*, fbclid, gclid, mc_* stripped.",
           "2) Create nsoh/web/__init__.py (a docstring only) and nsoh/web/policy.py with pure standard-library functions (urllib.parse) that satisfy the tests.",
           "3) run_tests until green."]),
    _step("S05", "W1", "Exfiltration guard for URLs and queries", ["GRD-01", "GRD-02"], ["3.5"],
          ["sym:nsoh/sensitive.py::is_sensitive_path"], ["nsoh/web/policy.py", "tests/test_web_policy.py"], ["tests/test_web_policy.py"],
          ["1) Add tests to tests/test_web_policy.py FIRST, one per clause of GRD-01: env value of a variable whose name contains KEY/TOKEN/SECRET/PASSWORD (8+ chars); each token shape (ghp_, github_pat_, sk-, AKIA, xox, JWT, -----BEGIN); a sensitive path; a verbatim run of 48+ characters copied from a file read in this session (the function takes the list of texts read). Add a test that the error names the rule and never contains the secret (GRD-02).",
           "2) Add the guard to nsoh/web/policy.py. 3) run_tests until green."]),
    _step("S06", "W1", "SSRF address classification, host matching, per-host rate limiter", ["MOD-07"], ["3.1", "3.4"],
          [], ["nsoh/web/policy.py", "tests/test_web_policy.py"], ["tests/test_web_policy.py"],
          ["1) Add tests FIRST: every address class refused (loopback, RFC1918, link-local including 169.254.169.254, CGNAT 100.64.0.0/10, multicast, reserved, unspecified, IPv4-mapped, 6to4, Teredo, and the decimal/octal/hex spellings of an IPv4 address); host matching by registrable suffix, never substring (`python.org` must NOT match `python.org.evil.com`); per-host minimum interval of 1 second using an injectable clock.",
           "2) Implement in nsoh/web/policy.py with the `ipaddress` module. 3) run_tests until green."]),
    _step("S07", "W1", "Gate W1", ["PHS-02"], ["4"], [], ["WEB_PROGRESS.md"], ["tests/test_web_policy.py"], [GATE_NOTE.format(ph="W1")]),
    # ---- W2
    _step("S08", "W2", "nsoh/web/net.py: Fetched, safe_fetch, pinned-IP connect, test-only loopback switch", ["MOD-02", "NET-02", "NET-04"], ["3.1"],
          LOCAL_SERVER + ["sym:nsoh/llm/client.py::OllamaLLM._post"], ["nsoh/web/net.py", "tests/test_web_net.py"], ["tests/test_web_net.py"],
          ["1) Tests FIRST in tests/test_web_net.py using a local http.server in a thread (pattern in READ). Loopback is allowed only through a keyword argument of safe_fetch used by the tests (name it `allow_loopback`); a test must show the default refuses 127.0.0.1.",
           "2) Create nsoh/web/net.py: a `Fetched` dataclass and `safe_fetch(url, policy, *, resolver=None, opener=None, allow_loopback=False) -> Fetched`: resolve the host ONCE, refuse if ANY address is in a refused class (use nsoh/web/policy.py), connect to the validated IP while sending the original Host header and the right SNI/certificate hostname.",
           "3) run_tests until green."]),
    _step("S09", "W2", "Redirects and retries", ["NET-03", "NET-07", "NET-08"], ["3.1"],
          [], ["nsoh/web/net.py", "tests/test_web_net.py"], ["tests/test_web_net.py"],
          ["1) Tests FIRST: at most 5 redirect hops, every hop re-validated (a redirect to 127.0.0.1 or 169.254.169.254 is refused), https->http refused; retries (max 2) only for timeouts, connection resets, 429, 502, 503, 504, with exponential backoff and jitter and Retry-After honoured (capped at 10 s, injectable sleep); a 404 and a 403 are NEVER retried.",
           "2) Implement in nsoh/web/net.py. 3) run_tests until green."]),
    _step("S10", "W2", "Timeouts, body cap, gzip safety, charset", ["NET-05", "NET-06", "NET-11"], ["3.1"],
          [], ["nsoh/web/net.py", "tests/test_web_net.py"], ["tests/test_web_net.py"],
          ["1) Tests FIRST: connect timeout 8 s and total 20 s (injectable); body cut at 3 MB while streaming; gzip and deflate decoded with a decompressed-size cap (a zip bomb is refused); charset order header, then <meta charset>, then BOM, then UTF-8 with errors=\"replace\" (one test per step of the order, including a wrong-charset page).",
           "2) Implement in nsoh/web/net.py. 3) run_tests until green."]),
    _step("S11", "W2", "Politeness: User-Agent, per-host interval, robots.txt", ["NET-09"], ["3.1"],
          [], ["nsoh/web/net.py", "tests/test_web_net.py"], ["tests/test_web_net.py"],
          ["1) Tests FIRST: the User-Agent string exactly as in NET-09 (with the real nsoh version substituted); a second request to the same host within 1 s waits (use the policy rate limiter with a fake clock); robots.txt is respected for page fetches (cached 24 h, fail-open when robots.txt cannot be fetched, a Disallow rule gives an error that names the rule).",
           "2) Implement in nsoh/web/net.py. 3) run_tests until green."]),
    _step("S12", "W2", "Gate W2", ["PHS-03"], ["4"], [], ["WEB_PROGRESS.md"], ["tests/test_web_net.py"], [GATE_NOTE.format(ph="W2")]),
    # ---- W3
    _step("S13", "W3", "Extraction core: drop rules, main-content choice, code and tables, invisible characters", ["EXT-01", "EXT-02", "EXT-03", "GRD-04"], ["3.2", "3.5"],
          [], ["nsoh/web/extract.py", "tests/test_web_extract.py", "tests/fixtures/web/docs_page.html", "tests/fixtures/web/hidden_injection.html"],
          ["tests/test_web_extract.py"],
          ["1) Create the fixtures FIRST: tests/fixtures/web/docs_page.html (a docs page with nav, footer, <main>, headings, a <pre><code> block with indentation, a table) and tests/fixtures/web/hidden_injection.html (hidden elements, aria-hidden, display:none, an HTML comment containing an instruction, zero-width and bidi characters).",
           "2) Tests FIRST in tests/test_web_extract.py, one per clause of EXT-01, EXT-02, EXT-03 and GRD-04 (code keeps its indentation; hidden text and the comment are gone).",
           "3) Create nsoh/web/extract.py with html.parser. 4) run_tests until green."]),
    _step("S14", "W3", "Links table and JavaScript-only page detection", ["EXT-04", "EXT-05"], ["3.2"],
          [], ["nsoh/web/extract.py", "tests/test_web_extract.py", "tests/fixtures/web/js_shell.html", "tests/fixtures/web/links_page.html"],
          ["tests/test_web_extract.py"],
          ["1) Fixtures FIRST: tests/fixtures/web/links_page.html (relative links, duplicates, javascript:, mailto:, anchor-only links) and tests/fixtures/web/js_shell.html (almost no visible text, a big script payload).",
           "2) Tests FIRST for EXT-04 (resolved, deduped, numbered [1], [2]... in reading order; javascript:/mailto:/anchor-only dropped) and EXT-05 (explicit error with advice).",
           "3) Implement in nsoh/web/extract.py. 4) run_tests until green."]),
    _step("S15", "W3", "Content types", ["MOD-03", "NET-12"], ["3", "3.1"],
          [], ["nsoh/web/extract.py", "tests/test_web_extract.py"], ["tests/test_web_extract.py"],
          ["1) Tests FIRST, one per content type of NET-12: html, json (compact pretty print, clipped), xml/rss/atom (items), text/markdown/plain unchanged, pdf (text only if `pdftotext` is on PATH, otherwise a message saying so), images/binary (one metadata line).",
           "2) Implement in nsoh/web/extract.py. 3) run_tests until green."]),
    _step("S16", "W3", "Gate W3", ["PHS-04"], ["4"], [], ["WEB_PROGRESS.md"], ["tests/test_web_extract.py"], [GATE_NOTE.format(ph="W3")]),
    # ---- W4
    _step("S17", "W4", "nsoh/web/cache.py: sqlite cache with revalidation", ["MOD-04", "NET-13"], ["3", "3.1"],
          ["sym:nsoh/config.py::HarnessConfig"], ["nsoh/web/cache.py", "tests/test_web_cache.py"], ["tests/test_web_cache.py"],
          ["1) Tests FIRST in tests/test_web_cache.py (use a temporary directory, never the real .nsoh): key = normalised URL; TTL 1 h for HTML and 24 h for docs/API/static (injectable clock); ETag / If-Modified-Since revalidation and a 304 served from cache; the cache stores clean text, link table and metadata and NEVER cookies or request headers.",
           "2) Create nsoh/web/cache.py (sqlite3, database file `.nsoh/web_cache.db` under the state dir). 3) run_tests until green."]),
    _step("S18", "W4", "nsoh/web/browse.py: BrowseSession, passage ranking, per-turn budget", ["MOD-06", "TB-07", "TB-12", "GRD-07"], ["2", "3", "3.5"],
          ["sym:nsoh/session.py::Session", "sym:nsoh/retrieval/bm25.py::BM25", "sym:nsoh/tools/registry.py::ToolContext"],
          ["nsoh/web/browse.py", "tests/test_web_browse.py"], ["tests/test_web_browse.py"],
          ["1) Tests FIRST in tests/test_web_browse.py: history, current page and the numbered link table; paging; passage ranking with the existing BM25 class returning the top 5 passages of at most 700 characters with their page numbers; web_max_fetches_per_turn (default 12) enforced; the same URL is never fetched twice in one turn (answered from cache, and it says so).",
           "2) Create nsoh/web/browse.py with `BrowseSession`. 3) run_tests until green."]),
    _step("S19", "W4", "Gate W4", ["PHS-05"], ["4"], [], ["WEB_PROGRESS.md"], ["tests/test_web_cache.py", "tests/test_web_browse.py"], [GATE_NOTE.format(ph="W4")]),
    # ---- W5
    _step("S20", "W5", "nsoh/web/search.py: provider chain, SearXNG, Brave", ["MOD-05", "SRC-01", "SRC-02", "SRC-03"], ["3", "3.3"],
          [], ["nsoh/web/search.py", "nsoh/web/net.py", "tests/test_web_search.py"], ["tests/test_web_search.py", "tests/test_web_net.py"],
          ["1) Tests FIRST in tests/test_web_search.py: for source=auto|web the providers are tried in order until one returns results; SearXNG only when `web_searx_url` is set; Brave only when env NSOH_BRAVE_API_KEY is set, and the key is read ONLY inside nsoh/web/net.py and never appears in any output or log.",
           "2) Create nsoh/web/search.py (one small function per provider) and add the key accessor to nsoh/web/net.py. 3) run_tests on both test files until green."]),
    _step("S21", "W5", "DuckDuckGo HTML provider", ["SRC-04"], ["3.3"],
          [], ["nsoh/web/search.py", "tests/test_web_search.py", "tests/fixtures/web/ddg_results.html"], ["tests/test_web_search.py"],
          ["1) Save a realistic fixture tests/fixtures/web/ddg_results.html FIRST, then tests parsing it. Endpoint https://html.duckduckgo.com/html/ with POST q=.",
           "2) Implement the defensive parser in nsoh/web/search.py. 3) run_tests until green."]),
    _step("S22", "W5", "Specialised sources: Wikipedia, arXiv, PyPI, GitHub, StackExchange", ["SRC-05"], ["3.3"],
          [], ["nsoh/web/search.py", "tests/test_web_search.py", "tests/fixtures/web/wikipedia_search.json", "tests/fixtures/web/arxiv_feed.xml",
               "tests/fixtures/web/pypi_package.json", "tests/fixtures/web/github_search.json", "tests/fixtures/web/stackexchange_search.json"],
          ["tests/test_web_search.py"],
          ["1) One fixture and one parser test per source (files listed under EDIT). Endpoints: en.wikipedia.org API, export.arxiv.org API (Atom), pypi.org JSON, api.github.com search, api.stackexchange.com.",
           "2) Implement one small function per source in nsoh/web/search.py. 3) run_tests until green."]),
    _step("S23", "W5", "Bot-wall detection, circuit breaker, layout-change fixtures", ["SRC-06", "SRC-07", "SRC-08", "NET-10"], ["3.1", "3.3"],
          [], ["nsoh/web/search.py", "nsoh/web/net.py", "tests/test_web_search.py", "tests/fixtures/web/ddg_captcha.html", "tests/fixtures/web/ddg_changed_layout.html"],
          ["tests/test_web_search.py", "tests/test_web_net.py"],
          ["1) Tests FIRST: a CAPTCHA page and a changed-layout page each give the explicit message `provider X layout changed or blocked` and fall through to the next provider; the breaker opens after 3 consecutive failures and retries after 5 minutes (injectable clock); the result line names the provider that answered; search-provider API endpoints are exempt from robots.txt but obey the rate limit (NET-10).",
           "2) Implement. 3) run_tests on both test files until green."]),
    _step("S24", "W5", "Gate W5", ["PHS-06"], ["4"], [], ["WEB_PROGRESS.md"], ["tests/test_web_search.py"], [GATE_NOTE.format(ph="W5")]),
    # ---- W6
    _step("S25", "W6", "The `web` permission kind, rule specs and host matching", _ids("PRM", 1, 5), ["3.4"],
          PERM_READ, ["nsoh/permissions.py", "tests/test_web_permissions.py"], ["tests/test_web_permissions.py", "tests/test_fix_g1_permissions.py"],
          ["1) Tests FIRST in tests/test_web_permissions.py: rule specs `web`, `web(example.com)`, `web(*.python.org)`; matching by registrable host suffix, never substring; `Permissions.authorize(\"web\", target, where)` with target `search:<provider> <query>` or the sanitised URL.",
           "2) Edit nsoh/permissions.py ADDITIVELY: a dedicated `_web_match` (do not reuse the shell tokenizer) and the `web` kind. No existing behaviour may change. 3) run_tests on both test files until green."]),
    _step("S26", "W6", "Modes ask / auto / plan and the no-approver case", _ids("PRM", 6, 9), ["3.4"],
          PERM_READ, ["nsoh/permissions.py", "tests/test_web_permissions.py"], ["tests/test_web_permissions.py", "tests/test_fix_g1_permissions.py"],
          ["1) Tests FIRST: ask = first request to each new host and first search per provider per session asks, showing the exact URL/query and the rule `always` would store; auto = allowed unless a deny rule or the SSRF/exfiltration guard says no; plan = allowed only for hosts already covered by an allow rule, otherwise denied with the reason; `ctx.perms is None` is denied.",
           "2) Implement in nsoh/permissions.py (additive). 3) run_tests on both test files until green."]),
    _step("S27", "W6", "User-level switch and rules, off message, config fields", _ids("PRM", 10, 13), ["3.4"],
          ["sym:nsoh/config.py::user_config_dir", "sym:nsoh/config.py::HarnessConfig.permissions_path", "sym:nsoh/config.py::HarnessConfig", "sym:nsoh/config.py::_int",
           "sym:nsoh/repl.py::Repl.cmd_allow"],
          ["nsoh/config.py", "nsoh/web/policy.py", "tests/test_web_permissions.py"], ["tests/test_web_permissions.py"],
          ["1) Tests FIRST: web rules and the on/off switch are stored under `nsoh/config.py::user_config_dir`, keyed like `permissions_path`, NEVER in the repository, and a cloned repo cannot switch the network on; there is NO `HarnessConfig.web_enabled`; the exact message `web access is off: ask the human to run /web on` is produced when off; new typed and validated config fields web_timeout, web_max_bytes, web_cache_ttl, web_max_fetches_per_turn (12), web_respect_robots (True), web_searx_url.",
           "2) Edit nsoh/config.py additively; put the off message in nsoh/web/policy.py as `WEB_OFF_MESSAGE`. 3) run_tests until green."]),
    _step("S28", "W6", "Gate W6", ["PHS-07"], ["4"], [], ["WEB_PROGRESS.md"], ["tests/test_web_permissions.py", "tests/test_fix_g1_permissions.py"], [GATE_NOTE.format(ph="W6")]),
    # ---- W7
    _step("S29", "W7", "The web_search tool", ["TB-01", "TB-04"], ["2"],
          TOOL_READ, ["nsoh/web/tools.py", "tests/test_web_tools.py"], ["tests/test_web_tools.py"],
          ["1) Tests FIRST in tests/test_web_tools.py driving the tool through `Registry.call`: arguments exactly as in TB-01 (query of at most 300 characters, source, k of at most 8); output = rank, title, URL, one-line snippet, provider name.",
           "2) Create nsoh/web/tools.py with the web_search handler and its `Tool(...)` entry (readonly=True, local_only=True). 3) run_tests until green."]),
    _step("S30", "W7", "The web_fetch tool", ["TB-02", "TB-05", "TB-06", "TB-09", "TB-10", "TB-11", "TB-13"], ["2"],
          TOOL_READ, ["nsoh/web/tools.py", "tests/test_web_tools.py"], ["tests/test_web_tools.py"],
          ["1) Tests FIRST: arguments exactly as in TB-02; the header line format of TB-05; never more than the view budget (ctx.view_chars, else 6000); specific actionable errors (TB-09); never an empty success (TB-10); redirects are reported (TB-11); GET only, no JavaScript, cookies, logins, form posts or downloads (TB-13).",
           "2) Add the web_fetch handler in nsoh/web/tools.py. 3) run_tests until green."]),
    _step("S31", "W7", "The web_follow tool", ["TB-03"], ["2"],
          [], ["nsoh/web/tools.py", "tests/test_web_tools.py"], ["tests/test_web_tools.py"],
          ["1) Tests FIRST: web_follow(n, query?, page?) follows link number n of the page last fetched in this BrowseSession and behaves like web_fetch. 2) Add the handler. 3) run_tests until green."]),
    _step("S32", "W7", "Untrusted-content fence, no facts, citations, efficiency", ["TB-08", "GRD-03", "GRD-05", "GRD-06"], ["2", "3.5"],
          ["sym:nsoh/prompting.py::tool_output_note"], ["nsoh/web/tools.py", "tests/test_web_tools.py"], ["tests/test_web_tools.py"],
          ["1) Tests FIRST: every web result starts with `[web] untrusted content from <host>`; web text never goes into `facts` or `relations`; `{\"url\", \"fetched_at\", \"sha256\"}` is in `ToolResult.receipt`; the fetch tool's description tells the model to cite URL and fetch date in final answers and to use `query` instead of reading whole pages.",
           "2) Implement in nsoh/web/tools.py. 3) run_tests until green."]),
    _step("S33", "W7", "Wiring: builtin, toolbook, prompting", ["MOD-08", "INT-01", "INT-02", "INT-03"], ["3", "3.6"],
          ["file:nsoh/toolbook.py", "sym:nsoh/prompting.py::render_tools", "sym:nsoh/mcp_server.py::McpServer", "sym:nsoh/tools/builtin.py::default_registry"],
          ["nsoh/tools/builtin.py", "nsoh/toolbook.py", "nsoh/prompting.py", "tests/test_web_tools.py"], ["tests/test_web_tools.py", "tests/test_agent_servers_repl.py"],
          ["1) Tests FIRST: the three tools are in `default_registry()`; they are not exposed through the MCP server; `url` aliases link, href, uri, address, page_url resolve; each tool has an EXAMPLES entry; the tool list still renders within its budget; a ScriptedLLM agent run calls web_search then web_fetch.",
           "2) Make three SMALL additive edits: nsoh/tools/builtin.py (import WEB_TOOLS and extend BUILTIN), nsoh/toolbook.py (ALIASES and EXAMPLES), nsoh/prompting.py (the PHASES group and one guidance line). 3) run_tests on both test files until green."]),
    _step("S34", "W7", "Gate W7", ["PHS-08"], ["4"], [], ["WEB_PROGRESS.md"], ["tests/test_web_tools.py"], [GATE_NOTE.format(ph="W7")]),
    # ---- W8
    _step("S35", "W8", "`/web [on|off|status]` and the `--web` flag", [], ["3.6"],
          ["sym:nsoh/repl.py::Repl.cmd_mode", "sym:nsoh/repl.py::Repl.cmd_allow", "sym:nsoh/cli.py::main", "sym:nsoh/cli.py::cmd_chat", "sym:nsoh/telemetry.py::Telemetry.timed"],
          ["nsoh/repl.py", "nsoh/cli.py", "tests/test_web_cli.py"], ["tests/test_web_cli.py"],
          ["1) Tests FIRST in tests/test_web_cli.py: `/web on`, `/web off`, `/web status` (provider health, cache size and hit rate, rules); the global `--web` flag; web calls are timed with `tel.timed(\"web\")`.",
           "2) Edit nsoh/repl.py (a `cmd_web` method and the HELP text) and nsoh/cli.py (the flag). This step closes no ledger row; INT-04 closes in S36. Add the `## Progress` line for S35."]),
    _step("S36", "W8", "`nsoh web-check`", ["INT-04"], ["3.6", "4"],
          ["sym:nsoh/cli.py::cmd_models", "sym:nsoh/cli.py::main"], ["nsoh/cli.py", "tests/test_web_check.py"], ["tests/test_web_check.py"],
          ["1) Tests FIRST in tests/test_web_check.py using the local server: a few REAL-style requests (one search per provider, one docs page fetch, one 404, one redirect, a robots check) with PASS/FAIL per item, timings and exit code 0/1.",
           "2) Add `cmd_web_check` and its subparser in nsoh/cli.py (pattern: cmd_models and the `models` subparser). You cannot run it live; the human will. 3) run_tests until green."]),
    _step("S37", "W8", "Gate W8", ["PHS-09"], ["4"], [], ["WEB_PROGRESS.md"], ["tests/test_web_cli.py", "tests/test_web_check.py"], [GATE_NOTE.format(ph="W8")]),
    # ---- W9
    _step("S38", "W9", "README: Web access section", ["INT-05"], ["3.6", "5"],
          ["file:README.md"], ["README.md"], [],
          ["1) Add a short `Web access` section to README.md: the three tools, `/web`, `--web`, `nsoh web-check`, the safety model, honest limits (no JavaScript, heuristic extraction, DuckDuckGo markup can change, live behaviour unverified until `nsoh web-check` is run). Every claim must be true of the code you wrote."]),
    _step("S39", "W9", "Evidence for the goal and hard rules 1-12", ["GOAL-01", "GOAL-02", "GOAL-03"] + _ids("HR", 1, 12), ["0"],
          ["file:WEB_ACCESS_SPEC.md"], ["WEB_TRACE.md"], [],
          ["1) For each row, find the file, test or document that proves it and cite it (evidence rules at the top of WEB_TRACE.md). Examples: HR-03 `doc=pyproject.toml#dependencies = []`; HR-02 `impl=nsoh/web/net.py::safe_fetch` plus the stdlib-only note; HR-06 `test=tests/test_web_policy.py::<a test you wrote>`.",
           "2) If a rule has no proof yet, write the missing test now in tests/test_web_policy.py or tests/test_web_net.py (a NEW test, never an edit of an old one) and cite it. Run run_tests(paths=[\"tests/test_web_trace.py\"]) after EACH row."]),
    _step("S40", "W9", "Evidence for hard rules 13-23 and the progress protocol", _ids("HR", 13, 23) + ["PP-05", "PP-06", "PP-07"], ["0", "1"],
          ["file:WEB_PROGRESS.md"], ["WEB_TRACE.md"], [],
          ["1) Same procedure as S39 for HR-13 .. HR-23, PP-05, PP-06, PP-07. Examples: HR-13 `doc=nsoh/__init__.py#__version__` plus a note that it is unchanged; PP-05 (remember at each phase end) `doc=WEB_PROGRESS.md#[W1]` plus a `note=` quoting one of your remember notes; PP-06 and PP-07 `doc=WEB_PROGRESS.md### Progress` plus a note on how you resumed from the file and not from memory."]),
    _step("S41", "W9", "Definition of done and the hard-rule checklist", _ids("DOD", 1, 6), ["5"],
          ["file:WEB_PROGRESS.md"], ["WEB_PROGRESS.md", "WEB_TRACE.md"], [],
          ["1) Run `ruff check nsoh/web tests` via shell and fix findings in YOUR new files only (DOD-01).",
           "2) Under `## HARD RULES VERIFICATION` in WEB_PROGRESS.md write one `- [x]` line per hard rule (HR-02 .. HR-23, in order), each naming the test or check that proves it, then what the human should try first (DOD-06).",
           "3) Cite evidence for DOD-01 .. DOD-06 in WEB_TRACE.md."]),
    _step("S42", "W9", "Final audit and gate W9", ["PHS-10"], ["4", "5"],
          ["file:WEB_EXEC_PROTOCOL.md"], ["WEB_PROGRESS.md"], [],
          ["1) Final audit: re-read the spec in 120-line windows against the ledger; if a requirement has no row, do NOT add one: ask_user and quote it. 2) " + GATE_NOTE.format(ph="W9")]),
]


def spec_ranges(spec_text: str) -> dict:
    heads = [(i, re.match(r"^#{2,3} ([0-9]+(?:\.[0-9]+)?)\.? ", ln)) for i, ln in enumerate(spec_text.split("\n"), 1)]
    heads = [(i, m.group(1)) for i, m in heads if m]
    total = len(spec_text.split("\n"))
    return {key: (i, (heads[k + 1][0] - 1 if k + 1 < len(heads) else total)) for k, (i, key) in enumerate(heads)}


def check_steps(rows: list[dict], steps: list[dict] | None = None) -> None:
    """Every ledger row belongs to exactly one step, in that row's own phase; phases never go backwards."""
    steps = steps if steps is not None else STEPS
    owner: dict[str, str] = {}
    for s in steps:
        for rid in s["rows"]:
            assert rid not in owner, f"{rid} is in two steps ({owner[rid]} and {s['id']})"
            owner[rid] = s["id"]
    by_id = {r["id"]: r for r in rows}
    missing = [r for r in by_id if r not in owner]
    assert not missing, f"rows without a step: {missing}"
    unknown = [r for r in owner if r not in by_id]
    assert not unknown, f"steps cite unknown rows: {unknown}"
    for s in steps:
        for rid in s["rows"]:
            due = by_id[rid].get("due")
            assert due == s["phase"], f"{rid} is due {due} but sits in {s['id']} ({s['phase']})"
    phases = [PHASES.index(s["phase"]) for s in steps]
    assert phases == sorted(phases), "steps are out of phase order"
    assert len({s["id"] for s in steps}) == len(steps)


def ledger_lines(spec_text: str) -> dict:
    """Line number of every row's status line in WEB_TRACE.md. Only status lines ever change, so these numbers never move."""
    out = {}
    for i, ln in enumerate(render(build_rows(spec_text), None, spec_text).split("\n"), 1):
        m = ROW_RX.match(ln)
        if m:
            out[m["id"]] = i
    return out


def row_windows(ids: list[str], lines: dict, span: int = 100) -> list[tuple[int, int, list[str]]]:
    """Merge the status-line numbers of `ids` into few read_file windows of at most `span` lines."""
    pts = sorted((lines[i], i) for i in ids if i in lines)
    out: list[tuple[int, int, list[str]]] = []
    for n, rid in pts:
        if out and n + 3 - out[-1][0] <= span:
            out[-1] = (out[-1][0], n + 3, out[-1][2] + [rid])
        else:
            out.append((max(1, n - 1), n + 3, [rid]))
    return out


def render_step(s: dict, spec_text: str = "", compact: bool = False) -> str:
    rng = spec_ranges(spec_text) if spec_text else {}
    lines = [f"STEP {s['id']} · {s['phase']} · {s['title']}"]
    if s["spec"] and rng:
        lines.append("  SPEC (read_file path=\"WEB_ACCESS_SPEC.md\" start end): " + "; ".join(f"§{k} lines {rng[k][0]}-{rng[k][1]}" for k in s["spec"] if k in rng))
    reads = list(s["read"])
    if not compact:
        earlier = {e for t in STEPS[:STEPS.index(s)] for e in t["edit"]}
        for e in s["edit"] + ["WEB_PROGRESS.md"]:
            if (e in earlier or e == "WEB_PROGRESS.md") and e != "WEB_TRACE.md" and f"file:{e}" not in reads:
                reads.append(f"file:{e}")                       # it already exists: the harness refuses blind edits of it
    if reads:
        lines.append("  READ (before editing anything):")
        for r in reads:
            kind, _, target = r.partition(":")
            lines.append(f"    - read_symbol(symbol=\"{target}\")" if kind == "sym" else f"    - read_file(path=\"{target}\")")
    if not compact and s["rows"] and spec_text:
        lines.append("  READ these ledger lines (the harness refuses to edit lines you were not shown):")
        for a, b, ids in row_windows(s["rows"], ledger_lines(spec_text)):
            lines.append(f"    - read_file(path=\"WEB_TRACE.md\", start={a}, end={b})   rows {', '.join(ids)}")
    lines.append("  EDIT (only these files, plus the status lines of WEB_TRACE.md and `## Progress`/`## Next step` of WEB_PROGRESS.md):")
    lines += [f"    - {e}" for e in s["edit"]]
    if s["test"]:
        lines.append("  VERIFY: " + " then ".join(f"run_tests(paths=[\"{t}\"])" for t in s["test"]) + " then run_tests(paths=[\"tests/test_web_trace.py\"])")
    else:
        lines.append("  VERIFY: run_tests(paths=[\"tests/test_web_trace.py\"])")
    lines.append("  CLOSES ROWS: " + (", ".join(s["rows"]) if s["rows"] else "none (the Progress line is the proof this step is done)"))
    lines.append("  HOW:")
    lines += [f"    {h}" for h in s["how"]]
    if not compact:
        lines.append(f"  FINISH: set each closed row to DONE with evidence (WEB_EXEC_PROTOCOL.md section 3); append `- [{s['phase']}] {s['id']}: <what changed> | files: <paths> | tests: <names> | status: done` under `## Progress`; run run_tests(paths=[\"tests/test_web_trace.py\"]); print `STEP {s['id']} COMPLETE. Run /apply`.")
    return "\n".join(lines)


def progress_section(progress_text: str) -> str:
    m = re.search(r"^##+ Progress\s*\n(.*?)(?=^##|\Z)", progress_text or "", re.DOTALL | re.MULTILINE)
    return m.group(1) if m else ""


def next_step(rows: list[dict], progress_text: str):
    """-> (step | None, why). A step is finished when all its rows are DONE AND WEB_PROGRESS.md has a Progress line naming it."""
    status = {r["id"]: r["status"] for r in rows}
    prog = progress_section(progress_text)
    for s in STEPS:
        open_ids = [i for i in s["rows"] if status.get(i) != "DONE"]
        if open_ids:
            return s, f"rows still open: {', '.join(open_ids)}"
        if not re.search(rf"\b{s['id']}\b", prog):
            return s, f"its rows are DONE (or it has none) but `## Progress` in WEB_PROGRESS.md has no line naming {s['id']}: append `- [{s['phase']}] {s['id']}: ...`"
    return None, "every step is finished"


def render_step_list(spec_text: str) -> str:
    out = ["STEP LIST (reference only: run the next_step command instead of reading this; do the steps in this exact order)", ""]
    for s in STEPS:
        out += [render_step(s, spec_text, compact=True), ""]
    return "\n".join(out)


HEADER = """# WEB_TRACE: requirement ledger for WEB_ACCESS_SPEC.md

One row per requirement of the spec, in the spec's own words. This file is how you prove you did EVERYTHING it asks.

START HERE: THE ORDER OF WORK
1. Work through the steps S01, S02, S03 ... S42 in EXACTLY that order, ONE step per message. Never skip, reorder or merge steps.
   The full list is at the end of this file, but you never need to read it: ask for your next step.
2. To get your exact next step run this shell command (it only prints, and needs no approval):
       python -m pytest tests/test_web_trace.py -q -s -k next_step -p no:cacheprovider
   It prints: the spec lines to read, the exact files and symbols to READ, the exact files to EDIT, the tests to run, the ledger rows to close.
3. Read ONLY the files it lists. Edit ONLY the files it lists (plus status lines of this file and the Progress lines of WEB_PROGRESS.md).
4. Finish with the FINISH line of the step. Then STOP. The human starts the next step with a new message.

HOW TO USE
- Each row starts with a status line: `[ID] Wn STATUS: TODO | EVIDENCE: -`. `Wn` is the phase by which the row must be DONE.
- The ONLY thing you may edit is a status line (and nothing else in this file). The `REQ` and `CLAUSES` lines are locked by
  tests/test_web_trace.py: any change to them fails the suite. Do not delete, reword, merge, reorder or add rows.
- To finish a row, replace its status line with (this is the whole line):
  `[ID] Wn STATUS: DONE | EVIDENCE: impl=path::symbol; test=tests/test_x.py::test_name`
  Evidence tokens, separated by `; `:
    impl=<file>::<symbol>      a def/class/constant you wrote (the file and the symbol must exist)
    test=<tests/file>::<name>  a test function that exists and really asserts something
    doc=<file>#<text>          the file exists and contains that text (README / WEB_PROGRESS.md rows)
    note=<one sentence>        why this evidence covers the row (required on `proc` rows)
    gate=Wn                    for PHS rows only: the phase gate passed
- Row kinds: `code` needs impl+test. `doc` needs doc. `proc` needs note plus one of impl/test/doc. `gate` needs gate.
- A row with CLAUSES needs a test per clause (a), (b), ... Cite every test name in the evidence.
- Allowed statuses: TODO, DONE, BLOCKED. `BLOCKED` needs `EVIDENCE: reason=<why>` and an `ask_user` call. Never write PARTIAL,
  SKIPPED, N/A or DEFERRED: a row is either DONE with real evidence or it is not done.
- Evidence is checked mechanically (files, symbols and tests must exist). Never write evidence from memory: grep first.

ROWS
"""


def spec_map(spec_text: str) -> str:
    heads = [(i, ln) for i, ln in enumerate(spec_text.split("\n"), 1) if ln.startswith("#")]
    total = len(spec_text.split("\n"))
    lines = ["SPEC MAP (read_file WEB_ACCESS_SPEC.md with start/end; at most 120 lines per call):"]
    for k, (i, ln) in enumerate(heads):
        end = heads[k + 1][0] - 1 if k + 1 < len(heads) else total
        lines.append(f"  lines {i}-{end}: {ln.lstrip('# ').strip()[:70]}")
    return "\n".join(lines) + "\n\n"


def render(rows: list[dict], status: dict | None = None, spec_text: str = "") -> str:
    out = [HEADER.replace("ROWS\n", spec_map(spec_text) + "ROWS\n") if spec_text else HEADER]
    for r in rows:
        st = (status or {}).get(r["id"], ("TODO", "-"))
        out.append(f"[{r['id']}] {r['due']} STATUS: {st[0]} | EVIDENCE: {st[1]}")
        out.append(f"  REQ ({r['kind']}, spec §{r['sec']}): {r['text']}")
        cl = clauses(r["text"]) if r["kind"] == "code" else []
        if cl:
            out.append("  CLAUSES: " + " ".join(f"({chr(97 + i)}) {c}" for i, c in enumerate(cl)))
        out.append("")
    if spec_text:
        out += ["", render_step_list(spec_text)]
    return "\n".join(out)


ROW_RX = re.compile(r"^\[(?P<id>[A-Z]+-\d+)\] (?P<due>W\d) STATUS: (?P<status>\w+) \| EVIDENCE: (?P<ev>.*)$")
REQ_RX = re.compile(r"^  REQ \((?P<kind>\w+), spec §(?P<sec>[^)]*)\): (?P<text>.*)$")


def parse_ledger(text: str) -> list[dict]:
    rows, cur = [], None
    for ln in text.split("\n"):
        m = ROW_RX.match(ln)
        if m:
            cur = {**m.groupdict(), "req": "", "kind": "", "clauses": "", "line": ln}
            rows.append(cur)
            continue
        if cur is None:
            continue
        m = REQ_RX.match(ln)
        if m:
            cur["kind"], cur["req"] = m.group("kind"), m.group("text")
        elif ln.startswith("  CLAUSES: "):
            cur["clauses"] = ln
    return rows


def protected_hashes(root: Path = ROOT) -> dict:
    files = list(PROTECTED) + sorted(p.relative_to(root).as_posix() for d in ("nsoh/verify", "nsoh/patching")
                                      for p in (root / d).glob("*.py"))
    return {f: sha_file(root / f) for f in files if (root / f).exists()}


def constants(rows: list[dict], root: Path = ROOT) -> str:
    version = re.search(r'__version__ = "([^"]+)"', (root / "nsoh/__init__.py").read_text()).group(1)
    body = "\n".join(f"{r['id']}\t{r['due']}\t{r['kind']}\t{r['text']}" for r in rows)
    lines = ["# BEGIN GENERATED (python scripts/webtrace.py --write)",
             f'SPEC_SHA256 = "{sha_file(SPEC)}"',
             f'TOOLING_SHA256 = "{sha_file(Path(__file__))}"',
             f'PROTOCOL_SHA256 = "{sha_file(ROOT / "WEB_EXEC_PROTOCOL.md")}"',
             f"ROW_COUNT = {len(rows)}",
             f'REQ_SHA256 = "{sha(body)}"',
             f'BASELINE_VERSION = "{version}"',
             "PROTECTED = {"] + [f'    "{k}": "{v}",' for k, v in protected_hashes(root).items()] + ["}", "# END GENERATED"]
    return "\n".join(lines)


def write(reset: bool = False) -> None:
    rows = build_rows(SPEC.read_text(encoding="utf-8"))
    check_steps(rows)
    old = {r["id"]: r for r in parse_ledger(LEDGER.read_text(encoding="utf-8"))} if LEDGER.exists() and not reset else {}
    status = {i: (o["status"], o["ev"]) for i, o in old.items() if i in {r["id"] for r in rows}
              and norm(o["req"]) == norm(next(r["text"] for r in rows if r["id"] == i))}
    LEDGER.write_text(render(rows, status, SPEC.read_text(encoding="utf-8")), encoding="utf-8")
    t = TESTFILE.read_text(encoding="utf-8")
    t = re.sub(r"# BEGIN GENERATED.*?# END GENERATED", lambda _: constants(rows), t, flags=re.DOTALL)
    TESTFILE.write_text(t, encoding="utf-8")
    print(f"{len(rows)} rows; kept status of {len(status)}")


def status() -> None:
    rows = parse_ledger(LEDGER.read_text(encoding="utf-8"))
    for ph in PHASES:
        mine = [r for r in rows if r["due"] == ph]
        done = sum(r["status"] == "DONE" for r in mine)
        print(f"{ph}: {done}/{len(mine)} DONE" + ("" if done == len(mine) else "   open: " + ", ".join(r["id"] for r in mine if r["status"] != "DONE")))
    print(f"TOTAL: {sum(r['status'] == 'DONE' for r in rows)}/{len(rows)} DONE")


if __name__ == "__main__":
    if "--status" in sys.argv:
        status()
    elif "--next" in sys.argv:
        step, why = next_step(parse_ledger(LEDGER.read_text(encoding="utf-8")), PROGRESS.read_text(encoding="utf-8") if PROGRESS.exists() else "")
        print(render_step(step, SPEC.read_text(encoding="utf-8")) + f"\nWHY THIS STEP: {why}" if step else why)
    elif "--write" in sys.argv or "--reset" in sys.argv:
        write(reset="--reset" in sys.argv)
    else:
        print(__doc__)
