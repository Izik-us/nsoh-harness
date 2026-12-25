import json

from nsoh.config import HarnessConfig
from nsoh.llm.client import ScriptedLLM
from nsoh.memory.manager import MemoryManager
from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import ToolContext
from nsoh.workspace import Workspace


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


def test_context_block_losslessly_factorizes_valid_ids(toy):
    (toy / "pkg" / "big.py").write_text(
        "".join(f"def helper_function_number_{i}():\n    return {i}\n" for i in range(1500)),
        encoding="utf-8",
    )
    ws, _, _ = ctx_for(toy)
    block = ws.book.context_block()
    valid = json.loads(next(line.removeprefix("valid=") for line in block.splitlines() if line.startswith("valid=")))
    decoded = [
        file + "::" + prefix + suffix
        for file, prefix, suffixes in valid
        for suffix in suffixes
    ]

    assert decoded == ws.book.ids
    assert len(block) < 10000
    ws.close()
