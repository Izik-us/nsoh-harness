"""A reply that is wrong only in a way the harness can fix is fixed; one it cannot fix is explained precisely.

Replays the failure from a real run: the model called `add_notebook_cell` with `type` instead of `cell_type` (plus a
decorative `title`) six times in a row, because the retry note only said "schema validation failed" and never showed the
tool's real signature. No live Ollama is involved: model replies come from ScriptedLLM.
"""
import json

import pytest

from nsoh.core.agent import AgentLoop
from nsoh.core.prompting import CONTRACT, tool_schema
from nsoh.core.workspace import Workspace
from nsoh.llm.client import ScriptedLLM, validate
from nsoh.memory.manager import MemoryManager
from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import Tool, ToolResult
from nsoh.utilities import argguard
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.permissions import Permissions

REG = default_registry()
NB = {"nbformat": 4, "nbformat_minor": 5, "metadata": {},
      "cells": [{"cell_type": "markdown", "id": "intro", "metadata": {}, "source": ["# Class 1\n"]}]}
LOG_CALL = {"path": "Class 1.ipynb", "type": "code", "source": "marks = 70\nprint('pass' if marks >= 50 else 'fail')\n",
            "title": "add exam grading cell"}      # exactly what the model sent in the failing run (type + title)


def act(tool, args=None, thought="I will add the cell.", **extra):
    return {"thought": thought, "graph": [], "action": {"tool": tool, "args": args if args is not None else {}}, **extra}


def agent(toy, script, **cfg):
    (toy / "Class 1.ipynb").write_text(json.dumps(NB, indent=1), encoding="utf-8")
    config = HarnessConfig.load(toy, **cfg)
    llm = ScriptedLLM(script)
    ws = Workspace(config, llm)
    events = []
    ag = AgentLoop(ws, llm, REG, MemoryManager(config), config, perms=Permissions(None, mode="auto"), use_rag=False,
                   on_event=lambda kind, data: events.append((kind, data)))
    return ag, ws, llm, events


def cell_types(ws):
    return [c["cell_type"] for c in json.loads((ws.sb.path / "Class 1.ipynb").read_text(encoding="utf-8"))["cells"]]


# ------------------------------------------------------------------------------------------- the real failure
def test_the_logged_call_is_repaired_and_runs_on_the_first_reply(toy):
    ag, ws, llm, events = agent(toy, [act("add_notebook_cell", LOG_CALL), act("final", {"answer": "added"})])
    res = ag.run("add a final examination result grading cell to Class 1.ipynb")
    first = res.steps[0]
    assert first.tool == "add_notebook_cell" and first.ok, first.obs
    assert cell_types(ws) == ["markdown", "code"]
    assert "renamed `type` -> `cell_type`" in first.obs                     # the model is told what was fixed
    assert not [e for e in events if e[0] == "invalid"]                      # no resample, no 70-second round trip
    assert len(llm.calls) == 2                                               # the edit turn + the final turn
    ws.close()


def test_repaired_reply_validates_against_the_full_decoding_schema():
    reply, notes = argguard.repair_reply(act("add_notebook_cell", LOG_CALL), REG, repair_arguments=False)
    spec = REG.tools["add_notebook_cell"]
    reply["action"]["args"], more = argguard.repair_args(spec, reply["action"]["args"])
    assert validate(reply, tool_schema(REG)) == [] and more


def test_unfixable_call_gets_the_tools_real_signature_and_a_narrowed_schema(toy):
    broken = {"path": "Class 1.ipynb", "source": "x = 1\n"}                  # cell_type missing and nothing to rename
    ag, ws, llm, events = agent(toy, [act("add_notebook_cell", broken), act("add_notebook_cell", {**broken, "cell_type": "code"}),
                                      act("final", {"answer": "ok"})])
    res = ag.run("add a code cell to Class 1.ipynb")
    retry_prompt = llm.calls[1]["messages"][1]["content"]
    assert "add_notebook_cell(path: string, cell_type: \"code\"|\"markdown\"|\"raw\", source: string" in retry_prompt
    assert "required argument `cell_type` is missing" in retry_prompt and '"cell_type": "code"' in retry_prompt
    action = llm.calls[1]["schema"]["properties"]["action"]
    tools = [v["properties"]["tool"]["enum"][0] for v in action["anyOf"]]
    assert tools == ["add_notebook_cell", "final"] and "also" not in llm.calls[1]["schema"]["properties"]
    assert llm.calls[2]["schema"] is not llm.calls[1]["schema"] and len(llm.calls[2]["schema"]["properties"]["action"]["anyOf"]) > 10
    assert res.steps[0].ok and cell_types(ws) == ["markdown", "code"]
    ws.close()


def test_repeating_the_same_mistake_is_called_out_and_the_stop_message_says_why(toy):
    broken = act("add_notebook_cell", {"path": "Class 1.ipynb", "source": "x = 1\n"})
    ag, ws, llm, events = agent(toy, [broken], invalid_limit=3)
    res = ag.run("add a code cell")
    assert res.stopped == "invalid-json" and "Last problem:" in res.final and "cell_type" in res.final
    assert "REPEATED MISTAKE" in llm.calls[2]["messages"][1]["content"]
    assert "REPEATED MISTAKE" not in llm.calls[1]["messages"][1]["content"]
    ws.close()


# ------------------------------------------------------------------------------------------- the repair rules
def test_near_miss_names_extras_and_values_are_repaired():
    spec = REG.tools["add_notebook_cell"]
    out, notes = argguard.repair_args(spec, {"notebook": "a.ipynb", "kind": "Python", "content": ["a = 1\n", "b = 2\n"],
                                             "index": "2", "reason": "because"})
    assert out == {"path": "a.ipynb", "cell_type": "code", "source": "a = 1\nb = 2\n", "position": 2}
    assert len(notes) >= 5


def test_nested_objects_are_repaired_too():
    out, _ = argguard.repair_args(REG.tools["create_notebook"], {"path": "n.ipynb", "cells": [{"type": "md", "text": "# hi"}]})
    assert out["cells"] == [{"cell_type": "markdown", "source": "# hi"}]
    out, _ = argguard.repair_args(REG.tools["edit"], {"edits": {"path": "a.py", "old": "x", "new": "y"}})
    assert out["edits"] == [{"file": "a.py", "search": "x", "replace": "y"}]


def test_ambiguous_or_conflicting_keys_are_never_guessed():
    two = Tool("t", "d", {"cell_a": ("string", False, ""), "cell_b": ("string", False, "")}, lambda a, c: ToolResult(True, ""))
    out, notes = argguard.repair_args(two, {"cell": "x"})
    assert out == {"cell": "x"} and not notes                                # both cell_a and cell_b fit: leave it to the validator
    spec = REG.tools["add_notebook_cell"]
    out, _ = argguard.repair_args(spec, {"path": "a.ipynb", "cell_type": "code", "type": "markdown", "source": "x"})
    assert out["cell_type"] == "code" and out["type"] == "markdown"          # a supplied value is never overwritten
    out, _ = argguard.repair_args(REG.tools["read_file"], {"path": "a.py", "bogus": 1})
    assert out == {"path": "a.py", "bogus": 1}                               # unknown and not decorative: reported, not hidden


def test_reply_shape_is_repaired():
    reg = REG
    reply, _ = argguard.repair_reply({"tool": "Read-File", "arguments": {"path": "a.py"}}, reg)
    assert reply == {"thought": "", "action": {"tool": "read_file", "args": {"path": "a.py"}}}
    reply, _ = argguard.repair_reply({"thought": "t", "action": {"tool": "spec_check"}}, reg)
    assert reply["action"]["args"] == {}                                      # a no-argument tool needs no `args` key
    reply, _ = argguard.repair_reply({"thought": "t", "action": {"tool": "final", "args": {"summary": "done"}}}, reg)
    assert reply["action"]["args"] == {"answer": "done"}
    reply, _ = argguard.repair_reply({"thought": "t", "action": {"tool": "read_file", "args": json.dumps({"path": "a.py"})}}, reg)
    assert reply["action"]["args"] == {"path": "a.py"}


def test_explain_failure_names_valid_tools_and_the_missing_answer():
    text, tool, _ = argguard.explain_failure(REG, act("read_filee", {"path": "a.py"}), [])
    assert "read_file" in text and tool is None
    text, tool, _ = argguard.explain_failure(REG, act("final", {}), [])
    assert "answer" in text and tool is None
    text, tool, in_also = argguard.explain_failure(
        REG, act("search_code", {"query": "x"}, also=[{"tool": "find_callers", "args": {"name_of_symbol": "a", "depth2": 1}}]), [])
    assert tool == "find_callers" and in_also and "find_callers(symbol: string)" in text


# ------------------------------------------------------------------------------------------- prompt and schema
def test_signatures_show_enum_values_and_the_contract_states_the_rule():
    spec = REG.tools["add_notebook_cell"].spec()
    assert 'cell_type: "code"|"markdown"|"raw"' in spec and "title?: string" in spec
    assert "Argument names are EXACT" in CONTRACT and "cell_type" in CONTRACT


@pytest.mark.parametrize("name", ["add_notebook_cell", "edit", "read_file"])
def test_focused_schema_admits_only_that_tool_and_final(name):
    schema = tool_schema(REG, 3, False, focus=name)
    names = [v["properties"]["tool"]["enum"][0] for v in schema["properties"]["action"]["anyOf"]]
    assert names == [name, "final"] and "also" not in schema["properties"]
    assert len(json.dumps(schema)) < len(json.dumps(tool_schema(REG, 3, True))) / 10
