from nsoh.core.agent import AgentLoop
from nsoh.core.symbolbook import is_test_case
from nsoh.core.workspace import Workspace
from nsoh.llm.client import ScriptedLLM
from nsoh.memory.manager import MemoryManager
from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import ToolContext
from nsoh.utilities.config import HarnessConfig


def ctx_for(toy):
    cfg = HarnessConfig.load(toy)
    ws = Workspace(cfg, ScriptedLLM([{}]))
    return ws, ToolContext(ws, MemoryManager(cfg), cfg, ws.llm), default_registry()


def test_dotted_import_path_resolves_and_teaches(toy):
    ws, ctx, reg = ctx_for(toy)
    r = reg.call("read_symbol", {"symbol": "pkg.core.add"}, ctx)          # the exact failure seen with v0.3
    assert r.ok and "return a - b" in r.output and "resolved 'pkg.core.add' -> pkg/core.py::add" in r.output
    assert reg.call("read_symbol", {"symbol": "pkg/core.py::Calculator.total"}, ctx).output.count("resolved") == 0
    assert reg.call("find_callers", {"symbol": "pkg.core.add()"}, ctx).ok
    ws.close()


def test_module_and_typo_errors_are_actionable(toy):
    ws, ctx, reg = ctx_for(toy)
    r = reg.call("read_symbol", {"symbol": "pkg.core"}, ctx)
    assert not r.ok and "MODULE" in r.output and "pkg/core.py::add" in r.output
    r = reg.call("read_symbol", {"symbol": "Calculater.totl"}, ctx)
    assert not r.ok and "Did you mean" in r.output and "Calculator.total" in r.output
    r = reg.call("read_symbol", {"symbol": "Calculator.totall"}, ctx)             # unambiguous near-miss is auto-corrected
    assert r.ok and "auto-corrected" in r.output
    ws.close()


def test_valid_symbols_and_corrections_persist_across_restarts(toy):
    ws, ctx, reg = ctx_for(toy)
    reg.call("read_symbol", {"symbol": "pkg.util.double"}, ctx)
    n = len(ws.book)
    ws.close()
    import json
    data = json.loads((toy / ".nsoh" / "symbolbook.json").read_text(encoding="utf-8"))
    assert data["count"] == n and "pkg/core.py::add" in data["valid"] and data["learned"]["pkg.util.double"] == "pkg/util.py::double"
    ws2, ctx2, reg2 = ctx_for(toy)
    assert ws2.book.resolve("pkg.util.double").how == "learned"
    ids = reg2.call("list_symbols", {"path": "pkg/core.py"}, ctx2).output
    assert "pkg/core.py::Calculator.mean" in ids and "pkg/util.py" not in ids
    ws2.close()


def test_long_symbols_are_paged_not_truncated(toy):
    body = "def big(x):\n" + "".join(f"    x += {i}\n" for i in range(300)) + "    return x\n"
    (toy / "pkg" / "big.py").write_text(body, encoding="utf-8")
    ws, ctx, reg = ctx_for(toy)
    p1 = reg.call("read_symbol", {"symbol": "big"}, ctx).output
    assert "PART 1 of 3" in p1 and "PART MAP" in p1 and "x += 0" in p1 and "x += 299" not in p1
    p3 = reg.call("read_symbol", {"symbol": "big", "part": 3}, ctx).output
    assert "x += 299" in p3 and "return x" in p3
    ws.close()


def _ungroup(block):
    """Rebuild ids from the grouped listing."""
    ids, folder = [], ""
    body = block.split("\nlearned=")[0].split("\n")[4:]
    for line in body:
        if not line.startswith(" "):
            folder = "" if line == "./" else line
            continue
        base, _, rest = line[1:].partition(": ")
        stack, word = [], ""
        for ch in rest + " ":
            if ch == "{":
                if not word.endswith("."):
                    ids.append(f"{folder}{base}::" + ".".join(stack + [word]))
                stack.append(word.rstrip("."))
                word = ""
            elif ch in " }":
                if word:
                    ids.append(f"{folder}{base}::" + ".".join(stack + [word]))
                    word = ""
                if ch == "}":
                    stack.pop()
            else:
                word += ch
    return ids


def test_context_block_lists_every_non_test_symbol_losslessly(toy):
    (toy / "pkg" / "big.py").write_text(
        "".join(f"def helper_function_number_{i}():\n    return {i}\n" for i in range(1500)),
        encoding="utf-8",
    )
    ws, _, _ = ctx_for(toy)
    want = sorted(i for i in ws.book.ids if not is_test_case(ws.index.symbols[i]))
    block = ws.book.context_block()
    assert sorted(_ungroup(block)) == want
    assert "tests/" not in block and "test_add" not in block
    ws.close()


def test_file_and_method_without_class_is_completed(toy):
    ws, _, _ = ctx_for(toy)
    r = ws.book.resolve("pkg/core.py::mean")
    assert r.symbol.id == "pkg/core.py::Calculator.mean"
    ws.close()


def test_ambiguous_name_narrows_the_next_reply_to_real_ids(toy):
    (toy / "pkg" / "uses_old.py").write_text("from .old import add\n\n\ndef f():\n    return add(1, 2)\n", encoding="utf-8")
    ws, _, _ = ctx_for(toy)
    llm = ScriptedLLM([
        {"thought": "t", "action": {"tool": "read_symbol", "args": {"symbol": "add"}}},
        {"thought": "t", "action": {"tool": "read_symbol", "args": {"symbol": "pkg/core.py::add"}}},
        {"thought": "t", "action": {"tool": "final", "args": {"answer": "ok"}}},
    ])
    res = AgentLoop(ws, llm, default_registry(), MemoryManager(ws.cfg), ws.cfg, use_rag=False).run("read add")
    assert res.steps[0].ok is False and res.steps[1].ok is True
    args = llm.calls[1]["schema"]["properties"]["action"]["anyOf"][0]["properties"]["args"]
    assert set(args["properties"]["symbol"]["enum"]) == {"pkg/core.py::add", "pkg/old.py::add"}
    later = llm.calls[2]["schema"]["properties"]["action"]["anyOf"]
    assert not any("enum" in v["properties"]["args"]["properties"].get("symbol", {}) for v in later)
    ws.close()


def test_wrong_class_in_front_of_a_name_is_completed_and_said(toy):
    ws, _, _ = ctx_for(toy)
    for ref in ("pkg/core.py::Calculator.add", "pkg/core.py:Calculator.add"):
        r = ws.book.resolve(ref, allow_fuzzy=False)
        assert r.symbol.id == "pkg/core.py::add" and "resolved" in r.note
    ws.close()


def test_plain_names_come_before_class_groups(toy):
    ws, _, _ = ctx_for(toy)
    line = next(x for x in ws.book.context_block().splitlines() if x.startswith(" core.py: "))
    assert line.index("add") < line.index("Calculator{")
    ws.close()


def test_helpers_are_listed_and_test_cases_are_not(toy):
    (toy / "tests" / "conftest.py").write_text("def make_thing():\n    return 1\n", encoding="utf-8")
    ws, _, _ = ctx_for(toy)
    block = ws.book.context_block()
    assert "make_thing" in block and "test_add" not in block
    ws.close()


def test_task_names_linked_tests_only_for_its_own_symbols(toy):
    ws, _, _ = ctx_for(toy)
    assert ws.book.task_symbols("please add a note to the file") == []
    ids = ws.book.task_symbols("why is Calculator.total wrong?")
    assert ids == ["pkg/core.py::Calculator.total"]
    assert "tests/test_core.py::test_total" in ws.book.tests_block(ids)
    llm = ScriptedLLM([{"thought": "t", "action": {"tool": "final", "args": {"answer": "ok"}}}])
    AgentLoop(ws, llm, default_registry(), MemoryManager(ws.cfg), ws.cfg, use_rag=False).run("fix Calculator.total")
    assert "# TESTS FOR THIS TASK" in llm.calls[0]["messages"][1]["content"]
    ws.close()


def test_task_that_names_a_function_reads_just_that_function(toy):
    filler = "".join(f"def other_{i}():\n    return {i}\n\n\n" for i in range(100))
    (toy / "pkg" / "long.py").write_text(filler + "def wanted_thing():\n    return 'here'\n", encoding="utf-8")
    ws, _, _ = ctx_for(toy)
    llm = ScriptedLLM([
        {"thought": "t", "action": {"tool": "read_file", "args": {"path": "pkg/long.py"}}},
        {"thought": "t", "action": {"tool": "read_file", "args": {"path": "pkg/long.py", "start": 1, "end": 20}}},
        {"thought": "t", "action": {"tool": "final", "args": {"answer": "ok"}}},
    ])
    res = AgentLoop(ws, llm, default_registry(), MemoryManager(ws.cfg), ws.cfg, use_rag=False).run("what does wanted_thing do?")
    assert "pkg/long.py::wanted_thing (lines" in llm.calls[0]["messages"][1]["content"]
    assert "return 'here'" in res.steps[0].obs and "other_50" not in res.steps[0].obs
    assert "other_0" in res.steps[1].obs
    ws.close()
