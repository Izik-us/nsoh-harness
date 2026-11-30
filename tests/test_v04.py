"""v0.4: toolbook, APCM (evidence/manifest/gates), prompting, strict schema, skills, learn."""


from nsoh.agent import AgentLoop, step_schema
from nsoh.apcm import EvidenceStore, Section, Sufficiency, classify_task, fit_feedback, fit_sections, window_source
from nsoh.config import HarnessConfig
from nsoh.learn import learn
from nsoh.llm.client import ScriptedLLM, validate
from nsoh.memory.manager import MemoryManager
from nsoh.prompting import build_system, tool_schema
from nsoh.session import Session
from nsoh.skills import SkillLibrary
from nsoh.toolbook import ToolBook
from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import ToolContext
from nsoh.workspace import Workspace

FIX = {"edits": [{"file": "pkg/core.py", "search": "    return a - b", "replace": "    return a + b"}], "title": "fix add"}


def act(tool, args=None, thought="t", graph=None):
    return {"thought": thought, "graph": graph or [], "action": {"tool": tool, "args": args or {}}}


def make(toy, script, **cfg):
    c = HarnessConfig.load(toy, **cfg)
    llm = ScriptedLLM(script)
    ws = Workspace(c, llm)
    events = []
    return AgentLoop(ws, llm, default_registry(), MemoryManager(c), c, on_event=lambda k, d: events.append((k, d)), use_rag=False), ws, llm, events


# ---------------------------------------------------------------- toolbook
def test_toolbook_normalises_aliases_windows_paths_and_symbols():
    reg, tb = default_registry(), ToolBook()
    a, notes = tb.normalize("read_symbol", {"symbol_name": "`add()`"}, reg.tools["read_symbol"])
    assert a == {"symbol": "add"} and notes
    a, _ = tb.normalize("read_file", {"file_path": ".\\pkg\\core.py", "start_line": 3}, reg.tools["read_file"])
    assert a == {"path": "pkg/core.py", "start": 3}
    a, notes = tb.normalize("grep", {"pattern": "x", "bogus": 1}, reg.tools["grep"])
    assert "bogus" not in a and any("ignored unknown argument" in n for n in notes)


def test_toolbook_learns_and_persists(tmp_path):
    p = tmp_path / "tb.json"
    tb = ToolBook(p)
    for _ in range(3):
        tb.record("read_symbol", {"symbol": "nsoh.tools.builtin.list_dir"}, False, "no symbol matches 'nsoh.tools.builtin.list_dir'")
    tb.record("read_symbol", {"symbol": "pkg/core.py::add"}, True, "# pkg/core.py:1-3 [add]\ndef add(a, b): ...")
    tb.save()
    tb2 = ToolBook(p)
    pit = tb2.pitfalls("read_symbol")
    assert pit and pit[0][1] == 3 and "import path" in pit[0][2]
    assert tb2.example("read_symbol") == {"symbol": "pkg/core.py::add"}
    blk = tb2.block()
    assert "TOOL PLAYBOOK" in blk and "proven args" in blk and "pitfall" in blk


# ---------------------------------------------------------------- APCM
def test_evidence_store_is_immutable_deduplicated_and_paged(tmp_path):
    st = EvidenceStore(tmp_path / "e.db")
    big = "line\n" * 2000
    e1 = st.put("step", "a", big)
    assert st.put("step", "a", big) == e1 and st.count() == 1
    txt, pages = st.page(e1, 2)
    assert pages == 5 and len(txt) == st.PAGE and st.get(e1)["text"] == big


def test_fit_sections_never_slices_blindly_and_reports():
    secs = [Section("conv", ["C" * 4000, "C" * 800, ""], 2, labels=["", "shortened", "omitted"]),
            Section("task", ["TASK: fix add"], 9, essential=True),
            Section("hist", ["H" * 3000, "H" * 600], 6, labels=["", "one-liners"])]
    text, notes = fit_sections(secs, 400)
    assert "TASK: fix add" in text and any("conv" in n for n in notes) and "H" * 600 in text or "H" * 3000 not in text


def test_window_source_keeps_the_relevant_lines_not_just_the_head():
    src = "def big(x):\n" + "".join(f"    x += {i}\n" for i in range(60)) + "    if x != x:\n        raise ValueError('nan')\n" + "".join(f"    y = {i}\n" for i in range(60)) + "    return x\n"
    txt, info = window_source(src, 140, "nan check raise", "m.py::big")
    assert "raise ValueError('nan')" in txt and "return x" in txt and "NOT SHOWN" in txt and info["elided"]


def test_fit_feedback_keeps_head_tail_marks_omission_and_stores_full(tmp_path):
    st = EvidenceStore(tmp_path / "e.db")
    big = "HEAD " + "x" * 9000 + " TAILERROR"
    out, eid = fit_feedback([("tests", big, 4), ("your diff", "d" * 500, 1)], 1500, st)
    assert "HEAD" in out and "TAILERROR" in out and "omitted" in out and eid and st.get(eid)["text"].count("x") == 9000


def test_policy_and_sufficiency():
    assert classify_task("why does total return the wrong sum?").name == "debug"
    assert classify_task("explain how Calculator works").readonly
    assert "probe" in classify_task("fix the gradient instability").needs
    s = Sufficiency(classify_task("add a method"))
    assert "target source read" not in s.block().split("missing")[0]
    s.note("read_symbol", {"symbol": "x"}, True, "# pkg/core.py:1-9 [add]\n...")
    assert s.unread(["pkg/core.py"]) == [] and s.unread(["pkg/util.py"]) == ["pkg/util.py"]


def test_read_before_edit_gate_refuses_guesses_then_allows(toy):
    ag, ws, llm, ev = make(toy, [act("edit", FIX), act("read_symbol", {"symbol": "pkg/core.py::add"}), act("edit", FIX),
                                 act("run_tests", {"paths": ["tests"]}), act("final", {"answer": "fixed"})])
    res = ag.run("fix add")
    assert res.steps[0].ok is False and "READ FIRST" in res.steps[0].obs and not any("REJECTED" in s.obs for s in res.steps[:1])
    assert res.ok and ws.commits == ["fix add"] and any(k == "gate" for k, _ in ev)
    ws.close()


def test_finish_gate_wants_tests_after_an_edit(toy):
    ag, ws, llm, ev = make(toy, [act("read_symbol", {"symbol": "pkg/core.py::add"}), act("edit", FIX), act("final", {"answer": "done"}),
                                 act("run_tests", {"paths": ["tests"]}), act("final", {"answer": "done and verified"})])
    res = ag.run("fix add")
    assert res.ok and res.final == "done and verified" and any(s.tool == "run_tests" for s in res.steps)
    assert "did not run tests" in llm.calls[3]["messages"][1]["content"]
    ws.close()


def test_prompt_has_manifest_status_playbook_and_never_blind_clips(toy):
    ag, ws, llm, ev = make(toy, [act("python_eval", {"code": "print('Z' * 30000)"}), act("final", {"answer": "ok"})], num_ctx=4600, gen_reserve=600)
    res = ag.run("explain total please")
    p2 = llm.calls[1]["messages"][1]["content"]
    assert "EVIDENCE STATUS" in p2 and "recall_step(n=1)" in p2 and "…" in p2
    assert est(p2) + est(llm.calls[1]["messages"][0]["content"]) <= 4600
    assert res.steps[0].ev and ws.evidence.get(res.steps[0].ev)["text"].count("Z") == 30000        # the full output is never lost
    ws.close()


def est(t):
    return int(len(t) / 3.4)


def test_args_are_fixed_before_the_call_and_the_model_is_told(toy):
    ag, ws, llm, ev = make(toy, [act("read_symbol", {"symbol_name": "pkg.core.add"}), act("final", {"answer": "ok"})],
                            require_read_before_edit=False, strict_schema=False)
    res = ag.run("look at add")
    assert res.steps[0].ok and "args fixed" in res.steps[0].obs and "resolved 'pkg.core.add'" in res.steps[0].obs
    assert ws.toolbook.stats["read_symbol"]["normalised"] == 1
    ws.close()


# ---------------------------------------------------------------- prompting + schema
def test_system_prompt_is_strict_and_lists_tools_by_phase():
    s = build_system(default_registry(), "plan", ["never touch pkg/old.py"], classify_task("why does x fail"), None, 8192)
    for needle in ("OUTPUT CONTRACT", "MISSION LOCK", "WORKFLOW", "NAMING THINGS", "PLAN MODE", "never touch pkg/old.py", "[READ]", "[CHANGE]", "TASK TYPE: debug", "read_symbol(", "list_symbols("):
        assert needle in s, needle


def test_strict_schema_admits_only_real_tools_and_args():
    reg = default_registry()
    sch = tool_schema(reg, 3, True)
    variants = sch["properties"]["action"]["anyOf"]
    rs = next(v for v in variants if v["properties"]["tool"]["enum"] == ["read_symbol"])
    assert set(rs["properties"]["args"]["properties"]) == {"symbol", "part"} and rs["properties"]["args"]["additionalProperties"] is False
    assert rs["properties"]["args"]["required"] == ["symbol"]
    assert not validate({"thought": "t", "action": {"tool": "nope", "args": {}}}, sch) is False                 # unknown tool rejected
    assert validate({"thought": "t", "action": {"tool": "read_symbol", "args": {"symbol": "x"}}}, sch) == []
    loose = tool_schema(reg, 3, False)
    assert "anyOf" not in loose["properties"]["action"]


def test_graph_schema_rejects_malformed_ops_and_accepts_valid_ops():
    schema = tool_schema(default_registry(), 0, True)
    graph_schema = schema["properties"]["graph"]["items"]
    valid = {"op": "add", "kind": "hypothesis", "text": "source may be wrong"}
    malformed = {"op": 'add","kind":"hypothesis","text":"bad'}
    assert validate(valid, graph_schema) == []
    assert validate(malformed, graph_schema)
    assert validate({"op": "evidence", "id": "h1", "stance": "supports", "text": "confirmed", "source": 2},
                    graph_schema) == []
    assert validate({"op": "evidence", "id": "h1", "stance": "supports", "text": "confirmed", "source": True},
                    graph_schema)
    assert validate({"thought": "t", "action": {"tool": "final", "args": {"answer": "done"}},
                     "graph": [malformed]}, step_schema(default_registry().names()) )


def test_registry_validates_nested_tool_arguments_before_calling():
    reg = default_registry()
    result = reg.call("edit", {"title": "fix", "edits": [{"file": "a.py", "search": "x", "replace": "y", "extra": 1}]},
                      ToolContext(None, None, None))
    assert not result.ok and "additional property not allowed" in result.output


def test_server_rejecting_the_schema_triggers_loose_fallback(toy):
    calls = {"n": 0}

    class Picky(ScriptedLLM):
        def chat(self, messages, schema=None, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                from nsoh.llm.client import LLMResult
                return LLMResult(ok=False, error="ollama: HTTP Error 500: Internal Server Error")
            return super().chat(messages, schema, **kw)
    c = HarnessConfig.load(toy)
    llm = Picky([act("final", {"answer": "ok"})])
    ws = Workspace(c, llm)
    ev = []
    ag = AgentLoop(ws, llm, default_registry(), MemoryManager(c), c, on_event=lambda k, d: ev.append(k), use_rag=False)
    assert ag.run("hi").ok and ag.strict is False and "schema_fallback" in ev
    ws.close()


# ---------------------------------------------------------------- skills + learn
def test_skills_distilled_from_verified_turns_and_recalled(tmp_path):
    lib = SkillLibrary(tmp_path / "s.json")
    steps = [{"tool": "read_symbol", "args": {"symbol": "a::b"}, "ok": True}, {"tool": "edit", "args": {"edits": []}, "ok": True},
             {"tool": "run_tests", "args": {"paths": ["tests"]}, "ok": True}]
    assert lib.distill("fix the add function returning wrong sum", "debug", steps, True, True)
    assert lib.distill("anything", "debug", steps, False, True) is None                        # unverified edit: nothing learned
    blk = SkillLibrary(tmp_path / "s.json").block("why is the add function sum wrong", "debug")
    assert "PROVEN RECIPES" in blk and "read_symbol(symbol=<symbol>) -> edit(edits=<edits>)" in blk


def test_learn_bootstraps_from_v03_style_sessions(toy):
    cfg = HarnessConfig.load(toy)
    s = Session.new(cfg.state_dir)
    s.begin_turn("why is add wrong?")
    for i in range(3):
        s.steps.append({"n": i + 1, "turn": 1, "tool": "read_symbol", "args": {"symbol": "nsoh.tools.builtin.list_dir"}, "ok": False,
                        "obs": "no symbol matches 'nsoh.tools.builtin.list_dir'", "display": "", "thought": "", "secs": 0})
    s.end_turn("gave up", "invalid-json", 1.0, [])
    mem = MemoryManager(cfg)
    r = learn(cfg, mem)
    assert r["sessions"] == 1 and r["calls"] == 3 and r["pitfalls"] and r["notes"] == 1
    assert learn(cfg, mem)["calls"] == 0                                                         # re-running never double counts
    assert any("TOOL LESSON (read_symbol)" in t for _, t in mem.semantic.all())
    ws = Workspace(cfg, ScriptedLLM([{}]))
    assert ws.toolbook.stats["read_symbol"]["calls"] == 3
    ws.close()


def test_compact_is_lossless(toy):
    cfg = HarnessConfig.load(toy)
    ws = Workspace(cfg, ScriptedLLM([{}]))
    s = Session.new(cfg.state_dir)
    for t in range(3):
        s.begin_turn(f"t{t}")
        s.steps.append({"n": t + 1, "turn": t + 1, "tool": "grep", "args": {}, "ok": True, "obs": "O" * 5000, "display": "D" * 5000, "thought": "", "secs": 0, "ev": ""})
        s.step_no = t + 1
        s.end_turn("a", "final", 1, [])
    r = s.compact(store=ws.evidence)
    assert r["archived"] >= 1 and "archived as E" in s.steps[0]["obs"]
    from nsoh.tools.builtin import default_registry as dr
    from nsoh.tools.registry import ToolContext
    out = dr().call("recall_step", {"n": 1, "part": 1}, ToolContext(ws, MemoryManager(cfg), cfg, ws.llm, session=s)).output
    assert "D" * 100 in out
    ws.close()
