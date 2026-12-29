"""G7: REPL/CLI settings and errors, cross-session state (fixes.md 6.1-6.3, 7.1, 7.2, 7.4, 7.5, 12.2-12.4)."""
import http.server
import io
import json
import socket
import threading
import time
import types

import pytest

from nsoh import cli
from nsoh.core.agent import AgentLoop
from nsoh.core.learn import learn
from nsoh.core.models import ModelManager
from nsoh.core.repl import Repl
from nsoh.core.session import Session
from nsoh.core.symbolbook import SymbolBook
from nsoh.core.toolbook import ToolBook
from nsoh.core.workspace import Workspace
from nsoh.index.store import Index
from nsoh.llm.client import OllamaLLM, ScriptedLLM
from nsoh.memory.manager import MemoryManager
from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import ToolContext
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.permissions import Permissions
from nsoh.utilities.telemetry import Telemetry
from nsoh.utilities.textio import child_env, read_json, write_json


def act(tool, args=None, thought="t"):
    return {"thought": thought, "graph": [], "action": {"tool": tool, "args": args or {}}}


def dead_url() -> str:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


class _Stub(http.server.BaseHTTPRequestHandler):
    models: list = []

    def log_message(self, *a):
        pass

    def _send(self, body: bytes, ctype="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(json.dumps({"models": self.models}).encode())

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/api/pull":
            lines = [{"status": "pulling manifest"}, {"error": "pull model manifest: file does not exist"}]
            self._send(b"".join(json.dumps(x).encode() + b"\n" for x in lines), "application/x-ndjson")
        else:
            self._send(b'{"error": "boom"}')


@pytest.fixture
def stub_server():
    servers = []

    def start(models):
        handler = type("H", (_Stub,), {"models": models})
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}"
    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def repl_for(toy, llm=None, **kw):
    cfg = HarnessConfig.load(toy, **kw)
    out = io.StringIO()
    r = Repl(cfg, llm or ScriptedLLM([{}]), Telemetry(), out, color=False, session=Session())
    return r, cfg, out


# ------------------------------------------------------------------ 6.1 /set
def test_set_parses_booleans_rejects_bad_values_and_unsupported_keys(toy):
    r, cfg, out = repl_for(toy)
    r.agent = object()
    r.slash("/set use_skills false")
    assert cfg.use_skills is False and r.agent is None
    r.slash("/set use_skills on")
    assert cfg.use_skills is True
    r.slash("/set strict_schema maybe")
    assert cfg.strict_schema is True and "true/false" in out.getvalue()
    out.truncate(0)
    r.slash("/set temps 0.1")
    assert cfg.temps == (0.2, 0.5, 0.8) and "temps =" not in out.getvalue() and "cannot" in out.getvalue()
    r.slash("/set num_ctx 0")
    r.slash("/set pack_budget -5")
    r.slash("/set max_steps lots")
    assert cfg.num_ctx == 60000 and cfg.pack_budget == 45000 and cfg.max_steps == 40
    r.slash("/set num_ctx 8192")
    assert cfg.num_ctx == 8192 and r.llm.num_ctx == 8192
    r.slash("/set temperature 0.6")
    assert cfg.temperature == 0.6
    r.slash("/set temperature 2.1")
    assert cfg.temperature == 0.6 and "from 0 to 2" in out.getvalue()


def test_tune_updates_temperature_and_context_for_session(toy):
    r, cfg, out = repl_for(toy, OllamaLLM("m", dead_url(), 60000))
    r.agent = object()

    r.slash("/tune temperature 0.65 ctx 16384")

    assert cfg.temperature == 0.65
    assert cfg.num_ctx == r.llm.num_ctx == 16384
    assert r.agent is None
    assert "temperature = 0.65; ctx = 16384" in out.getvalue()

    r.slash("/tune temp 0.25")
    assert cfg.temperature == 0.25 and cfg.num_ctx == 16384
    r.slash("/tune ctx 4096")
    assert cfg.temperature == 0.25 and cfg.num_ctx == r.llm.num_ctx == 4096


def test_tune_rejects_invalid_values_without_partial_changes(toy):
    r, cfg, out = repl_for(toy)
    r.slash("/tune temperature 0.8 ctx 512")
    assert cfg.temperature == 0.2 and cfg.num_ctx == 60000
    assert "at least 1024" in out.getvalue()

    out.truncate(0)
    r.slash("/tune temperature NaN")
    assert cfg.temperature == 0.2 and "from 0 to 2" in out.getvalue()


def test_chat_uses_tuned_session_temperature(toy):
    r, cfg, out = repl_for(toy)
    cfg.temperature = 0.8

    r.cmd_chat([], "hi")

    assert r.llm.calls[0]["temperature"] == 0.8


def test_load_applies_successful_fallback_context_to_runtime(toy):
    r, cfg, out = repl_for(toy, OllamaLLM("m", dead_url(), 262100))
    r.models.ensure = lambda name, num_ctx: {"ready": True, "num_ctx": 32768, "load_s": 0.1, "warnings": []}

    r.cmd_load([], "")

    assert cfg.num_ctx == r.llm.num_ctx == 32768
    assert "ctx 32768" in out.getvalue()


def test_set_model_and_url_reach_the_client_and_model_manager(toy):
    llm = OllamaLLM("m1", dead_url(), 8192)
    r, cfg, out = repl_for(toy, llm)
    r.slash("/set model other:7b")
    assert llm.model == cfg.model == "other:7b"
    r.slash("/set ollama_url http://example.invalid:9/")
    assert llm.url == r.models.url == "http://example.invalid:9" and cfg.ollama_url == "http://example.invalid:9/"


# ------------------------------------------------------------------ 6.2 apostrophes
def test_slash_commands_accept_apostrophes(toy):
    r, cfg, out = repl_for(toy)
    got = {}
    r.cmd_run = lambda a, rest: got.setdefault("run", rest)
    r.slash("/remember don't edit pkg/old.py")
    r.slash("/run fix the user's bug")
    r.slash("/set model it's")
    text = out.getvalue()
    assert "error" not in text.lower()
    assert any("don't edit" in t for _, t in r.mem.semantic.all())
    assert got["run"] == "fix the user's bug" and cfg.model == "it's"


def test_find_with_apostrophe(toy):
    cfg = HarnessConfig.load(toy)
    ws = Workspace(cfg, ScriptedLLM([{}]))
    out = io.StringIO()
    r = Repl(cfg, ScriptedLLM([{}]), Telemetry(), out, color=False, workspace=ws, session=Session())
    r.handle("/find the calculator's total")
    assert "error:" not in out.getvalue()
    ws.close()


# ------------------------------------------------------------------ 6.3 failures are reported
def test_chat_against_stopped_server_prints_the_error(toy):
    r, cfg, out = repl_for(toy, OllamaLLM("m", dead_url(), 8192))
    r.cmd_chat([], "hello")
    assert "ollama" in out.getvalue().lower() and "error" in out.getvalue().lower()


def test_models_distinguishes_unreachable_from_empty(toy, stub_server):
    r, cfg, out = repl_for(toy, OllamaLLM("m", dead_url(), 8192))
    r.models = ModelManager(r.llm.url)
    r.cmd_models([], "")
    assert "not reachable" in out.getvalue()
    url = stub_server([])
    r.models = ModelManager(url)
    out.truncate(0)
    r.cmd_models([], "")
    assert "no models" in out.getvalue()


def test_models_list_stars_only_the_exact_tag(toy, stub_server):
    url = stub_server([{"name": "gemma4:12b", "size": 1e9}, {"name": "gemma4:27b", "size": 2e9}])
    r, cfg, out = repl_for(toy, OllamaLLM("gemma4:12b", url, 8192))
    r.models = ModelManager(url)
    r.cmd_models([], "")
    lines = out.getvalue().splitlines()
    assert [l for l in lines if l.startswith("*")] == [l for l in lines if "gemma4:12b" in l]


def test_pull_shows_stream_error_and_cli_exits_nonzero(toy, stub_server, capsys):
    url = stub_server([])
    mm = ModelManager(url)
    events = []
    assert mm.pull("nope", events.append) is False
    assert "file does not exist" in mm.last_error
    r, cfg, out = repl_for(toy, OllamaLLM("m", url, 8192))
    r.models = mm
    r.cmd_pull([], "nope")
    assert "file does not exist" in out.getvalue()
    (toy / ".nsoh" / "config.json").write_text(json.dumps({"ollama_url": url}))
    for argv in (["models", "pull", "nope"], ["models", "info", "x"], ["models", "load", "x"]):
        with pytest.raises(SystemExit) as e:
            cli.main(["--repo", str(toy)] + argv)
        assert e.value.code not in (0, None)
    (toy / ".nsoh" / "config.json").write_text(json.dumps({"ollama_url": dead_url()}))
    for argv in (["models", "list"], ["models", "unload", "x"]):
        with pytest.raises(SystemExit) as e:
            cli.main(["--repo", str(toy)] + argv)
        assert e.value.code not in (0, None)
    assert "not reachable" in capsys.readouterr().err


# ------------------------------------------------------------------ 12.2 / 12.3 small REPL fixes
def test_focus_and_mentions_clamp_line_zero(toy):
    cfg = HarnessConfig.load(toy)
    ws = Workspace(cfg, ScriptedLLM([{}]))
    out = io.StringIO()
    r = Repl(cfg, ScriptedLLM([{}]), Telemetry(), out, color=False, workspace=ws, session=Session())
    r.cmd_focus([], "pkg/core.py:0-2")
    assert "def add(a, b):" in r.editor and "1-2" in out.getvalue()
    _, blocks = r.expand_mentions("see @pkg/core.py:0-2 now")
    assert "def add(a, b):" in blocks
    ws.close()


def test_steps_prints_usage_for_bad_values(toy):
    r, cfg, out = repl_for(toy)
    r.cmd_steps([], "0")
    r.cmd_steps([], "abc")
    assert cfg.max_steps == 40 and out.getvalue().count("usage: /steps") == 2
    out.truncate(0)
    r.cmd_steps([], "12")
    assert cfg.max_steps == 12 and "usage" not in out.getvalue()


# ------------------------------------------------------------------ 7.1 learn after a live turn
def test_learn_after_live_turn_changes_nothing(toy):
    cfg = HarnessConfig.load(toy, require_read_before_edit=False)
    llm = ScriptedLLM([act("find_callers", {"symbol": "add"}), act("final", {"answer": "add is called by total and double"})])
    ws = Workspace(cfg, llm)
    mem = MemoryManager(cfg)
    sess = Session.new(cfg.state_dir)
    ag = AgentLoop(ws, llm, default_registry(), mem, cfg, use_rag=False, session=sess, perms=Permissions(None, mode="auto"))
    res = ag.run("who calls add?")
    assert res.ok
    ws.close()
    before_tools = read_json(cfg.state_dir / "toolbook.json")["tools"]
    before_skills = read_json(cfg.state_dir / "skills.json", {})
    assert before_tools["find_callers"]["calls"] == 1
    learn(cfg, mem)
    assert read_json(cfg.state_dir / "toolbook.json")["tools"] == before_tools
    assert read_json(cfg.state_dir / "skills.json", {}).get("skills", before_skills.get("skills")) == before_skills.get("skills")


# ------------------------------------------------------------------ 7.2 saved corrections vs real names
def test_saved_correction_does_not_hide_a_new_real_symbol(toy):
    db = toy / ".nsoh" / "index.db"
    idx = Index(toy, db)
    idx.update()
    path = toy / ".nsoh" / "symbolbook.json"
    book = SymbolBook(idx, path)
    res = book.resolve("doubl")
    assert res.how == "fuzzy" and res.symbol.id == "pkg/util.py::double"
    (toy / "pkg" / "util.py").write_text((toy / "pkg" / "util.py").read_text() + "\n\ndef doubl(x):\n    return x\n")
    idx.update()
    assert book.resolve("doubl").symbol.id == "pkg/util.py::doubl"          # same book, index refreshed
    book2 = SymbolBook(idx, path)
    assert "doubl" not in book2.learned and book2.resolve("doubl").symbol.id == "pkg/util.py::doubl"
    idx.close()


# ------------------------------------------------------------------ 7.4 session storage
def _step(n, obs, ev=""):
    return types.SimpleNamespace(n=n, tool="grep", args={"pattern": "x"}, ok=True, thought="", secs=0.0, obs=obs, display=None, ev=ev)


def test_sessions_created_together_get_distinct_files(tmp_path):
    a, b = Session.new(tmp_path), Session.new(tmp_path)
    assert a.id != b.id and a.path != b.path and a.path.exists() and b.path.exists()


def test_steps_are_appended_not_rewritten(tmp_path):
    s = Session.new(tmp_path)
    s.begin_turn("task")
    s.record_step(_step(1, "first"))
    header = s.path.read_bytes()
    t0 = time.perf_counter()
    for i in range(2, 302):
        s.record_step(_step(i, "Z" * 20000))
    elapsed = time.perf_counter() - t0
    assert s.path.read_bytes() == header                    # header untouched by steps
    assert elapsed < 10
    s.end_turn("done", "final", 1.0, [])
    back = Session.load(s.path)
    assert len(back.steps) == 301 and back.step_no == 301 and back.steps[0]["obs"] == "first"
    assert [x["id"] for x in Session.list(tmp_path)] == [s.id] and Session.list(tmp_path)[0]["steps"] == 301


def test_direct_step_edits_and_compaction_persist(tmp_path):
    s = Session.new(tmp_path)
    for t in range(3):
        s.begin_turn(f"t{t}")
        s.steps.append({"n": t + 1, "turn": t + 1, "tool": "grep", "args": {}, "ok": True, "obs": "O" * 5000, "display": "", "thought": "", "secs": 0, "ev": ""})
        s.step_no = t + 1
        s.end_turn("a", "final", 1, [])
    s.compact()
    back = Session.load(s.path)
    assert len(back.steps) == 3 and "[compacted" in back.steps[0]["obs"] and back.steps[2]["obs"] == "O" * 5000


def test_large_outputs_reference_the_evidence_store(toy):
    cfg = HarnessConfig.load(toy)
    ws = Workspace(cfg, ScriptedLLM([{}]))
    big = "line of output\n" * 4000
    ev = ws.evidence.put("step", "test", big)
    s = Session.new(cfg.state_dir)
    s.begin_turn("t")
    s.record_step(_step(1, big, ev))
    s.end_turn("a", "final", 1, [])
    stored = Session.load(s.path).steps[0]
    assert len(stored["obs"]) < 10000 and stored["ev"] == ev
    out = default_registry().call("recall_step", {"n": 1, "part": 1},
                                  ToolContext(ws, MemoryManager(cfg), cfg, ws.llm, session=Session.load(s.path))).output
    assert "line of output" in out and "page 1 of" in out
    ws.close()


def test_repl_exit_without_turns_saves_no_session(toy):
    cfg = HarnessConfig.load(toy)
    lines = iter(["/quit"])
    Repl(cfg, ScriptedLLM([{}]), Telemetry(), io.StringIO(), lambda prompt="": next(lines), color=False).start(warm=False)
    assert not [p for p in (cfg.state_dir / "sessions").glob("*") if p.stat().st_size]
    assert Session.list(cfg.state_dir) == []


def test_evidence_store_retention(toy):
    cfg = HarnessConfig.load(toy)
    ws = Workspace(cfg, ScriptedLLM([{}]))
    old = ws.evidence.put("step", "old", "old text")
    ws.evidence.db.execute("UPDATE ev SET ts=? WHERE id=?", (time.time() - 400 * 86400, int(old[1:])))
    ws.evidence.db.commit()
    new = ws.evidence.put("step", "new", "new text")
    assert ws.evidence.prune(max_age_days=180) == 1
    assert ws.evidence.get(old) is None and ws.evidence.get(new) is not None
    ws.close()


# ------------------------------------------------------------------ 7.5 concurrent writers
def test_write_json_concurrent_writers_do_not_collide(tmp_path):
    path, errors = tmp_path / "state.json", []

    def worker(k):
        try:
            for i in range(40):
                write_json(path, {"k": k, "i": i})
        except Exception as e:           # pragma: no cover - the failure being tested
            errors.append(e)
    threads = [threading.Thread(target=worker, args=(k,)) for k in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and isinstance(read_json(path), dict)
    assert not [p for p in tmp_path.iterdir() if p.name != "state.json"]


def test_child_environment_drops_incomplete_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.bareRepository")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "explicit")
    env = child_env()
    assert not any(key.startswith("GIT_CONFIG_") for key in env)


def test_two_toolbook_writers_lose_no_update(tmp_path):
    path = tmp_path / "toolbook.json"
    a, b = ToolBook(path), ToolBook(path)
    a.record("grep", {"pattern": "x"}, True, "a useful result here")
    b.record("grep", {"pattern": "y"}, True, "another useful result")
    b.record("read_file", {"path": "p"}, False, "not a file inside the repo")
    a.ingest_session({"id": "s1", "steps": []})
    a.save()
    b.save()
    d = read_json(path)
    assert d["tools"]["grep"]["calls"] == 2 and d["tools"]["read_file"]["calls"] == 1 and "s1" in d["ingested"]
    assert ToolBook(path).stats["grep"]["ok"] == 2


def test_concurrent_toolbook_threads_lose_no_update(tmp_path):
    path = tmp_path / "toolbook.json"

    def worker():
        book = ToolBook(path)
        for _ in range(10):
            book.record("grep", {"pattern": "x"}, True, "ok")
            book.dirty = True
            book.save()
    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert ToolBook(path).stats["grep"]["calls"] == 40


def test_two_symbolbook_writers_keep_both_corrections(toy):
    idx = Index(toy, toy / ".nsoh" / "index.db")
    idx.update()
    path = toy / ".nsoh" / "symbolbook.json"
    a, b = SymbolBook(idx, path), SymbolBook(idx, path)
    assert a.resolve("doubl").ok and b.resolve("Calculater.total").ok
    learned = read_json(path)["learned"]
    assert "doubl" in learned and "Calculater.total" in learned
    idx.close()


def test_index_views_with_different_roots_do_not_thrash_a_shared_db(tmp_path):
    r1, r2 = tmp_path / "r1", tmp_path / "r2"
    for r, body in ((r1, "def a():\n    pass\n"), (r2, "def b():\n    pass\n")):
        r.mkdir()
        (r / "x.py").write_text(body)
    (r1 / "y.py").write_text("def c():\n    pass\n")
    db = tmp_path / "index.db"
    i1, i2 = Index(r1, db), Index(r2, db)
    i1.update()
    i2.update()
    st = i1.update()
    assert st["reindexed"] == 0 and "x.py::a" in i1.symbols and "y.py::c" in i1.symbols
    assert i2.update()["reindexed"] == 0 and "x.py::b" in i2.symbols
    i1.close()
    i2.close()


def test_searcher_and_summariser_and_memory_close_their_connections(toy):
    import sqlite3

    from nsoh.index.summaries import Summarizer
    from nsoh.retrieval.hybrid import Searcher
    cfg = HarnessConfig.load(toy)
    idx = Index(toy, toy / ".nsoh" / "index.db")
    idx.update()
    s = Searcher(idx, None, True, toy / ".nsoh" / "emb.db")
    s.close()
    sm = Summarizer(idx, None, toy / ".nsoh" / "summaries.db")
    sm.close()
    mem = MemoryManager(cfg)
    mem.close()
    for conn in (s.db, sm.db, mem.episodic.db, mem.semantic.db):
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
    idx.close()
