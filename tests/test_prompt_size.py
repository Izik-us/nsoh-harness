"""A large repository must not put its whole symbol list into every agent prompt."""
from nsoh.core.agent import AgentLoop
from nsoh.core.workspace import Workspace
from nsoh.llm.client import ScriptedLLM
from nsoh.memory.manager import MemoryManager
from nsoh.tools.builtin import default_registry
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.util import est_tokens


def _prompts(toy, script, rag=False):
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM(script)
    llm.num_ctx = 60000
    ws = Workspace(cfg, llm)
    AgentLoop(ws, llm, default_registry(), MemoryManager(cfg), cfg, use_rag=rag).run("explain add")
    ws.close()
    return [c["messages"][1]["content"] for c in llm.calls]


def _act(tool, args):
    return {"thought": "t", "action": {"tool": tool, "args": args}}


def test_large_symbolbook_is_complete_and_compact(toy):
    (toy / "pkg" / "big.py").write_text("".join(f"def helper_function_number_{i}():\n    return {i}\n" for i in range(1500)))
    prompt = _prompts(toy, [_act("final", {"answer": "ok"})])[0]
    assert "# SYMBOLBOOK (repository symbols" in prompt
    assert " big.py: " in prompt
    assert "helper_function_number_1499" in prompt
    assert "valid symbols" not in prompt
    assert est_tokens(prompt) < 13000


def test_growing_history_keeps_an_append_only_prefix(toy):
    first, second, third = _prompts(toy, [_act("read_file", {"path": "pkg/core.py"}), _act("grep", {"pattern": "add"}),
                                          _act("final", {"answer": "ok"})])
    # everything up to the end of the earlier history is unchanged, so the server's prompt cache can reuse it
    end = second.index("<<<END TOOL OUTPUT")
    assert third.startswith(second[:end])
