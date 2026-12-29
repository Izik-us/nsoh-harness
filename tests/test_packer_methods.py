from nsoh.index.graph import CodeGraph
from nsoh.index.store import Index
from nsoh.memory.constitution import Constitution
from nsoh.retrieval.packer import Packer
from nsoh.utilities.config import HarnessConfig


def test_method_target_gets_class_context(toy):
    c = HarnessConfig.load(toy)
    idx = Index(toy, toy / ".nsoh" / "i.db")
    idx.update()
    pack = Packer(CodeGraph(idx), c, Constitution()).build("fix mean", ["pkg/core.py::Calculator.mean"])
    assert "ENCLOSING CLASS" in pack.text and "def total(self, xs)" in pack.text
