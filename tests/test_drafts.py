import shutil

import pytest

from nsoh.config import HarnessConfig
from nsoh.llm.client import ScriptedLLM
from nsoh.memory.manager import MemoryManager
from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import ToolContext
from nsoh.workspace import Workspace

BAD = """def make():
    class Info:
        pass
    unused = 1
    return Info()


def read():
    return Info()
"""


@pytest.mark.skipif(shutil.which("ruff") is None, reason="needs ruff")
def test_rejected_new_file_is_kept_and_patched(toy):
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM([{}])
    ws = Workspace(cfg, llm)
    ctx, reg = ToolContext(ws, MemoryManager(cfg), cfg, llm), default_registry()
    r = reg.call("write_file", {"path": "pkg/iso.py", "content": BAD}, ctx)
    assert not r.ok and "DRAFT KEPT" in r.output and "defined inside make()" in r.output
    assert "warning only" in r.output
    r = reg.call("edit", {"edits": [{"file": "pkg/iso.py", "search": "def make():\n    class Info:\n        pass\n",
                                     "replace": "class Info:\n    pass\n\n\ndef make():\n"}]}, ctx)
    assert r.ok, r.output
    assert (ws.sb.path / "pkg" / "iso.py").exists() and not ws.drafts
    ws.close()
