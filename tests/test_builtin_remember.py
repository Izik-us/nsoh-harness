from types import SimpleNamespace

from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import ToolContext


def test_remember_tool_is_registered_and_persists_note():
    class Semantic:
        def __init__(self):
            self.notes = []

        def add(self, note):
            self.notes.append(note)
            return len(self.notes)

    semantic = Semantic()
    ctx = ToolContext(None, SimpleNamespace(semantic=semantic), None)

    result = default_registry().call(
        "remember",
        {"note": "WEB W9 done: dummy isolation and remember tool verified"},
        ctx,
    )

    assert result.ok
    assert result.mutated is True
    assert result.output == "saved note #1"
    assert semantic.notes == ["WEB W9 done: dummy isolation and remember tool verified"]
