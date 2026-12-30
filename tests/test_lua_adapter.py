from pathlib import Path

from nsoh.adapters.lua import LuaAdapter
from nsoh.adapters.registry import default_adapters, detect_adapter
from nsoh.index.store import Index


def test_lua_adapter_extracts_functions_methods_and_tables(tmp_path):
    path = tmp_path / "init.lua"
    source = """-- function hidden() end
local M = {}
function M.setup(opts)
    return opts
end
function M:refresh()
    return true
end
local function helper(value)
    return value
end
"""
    result = LuaAdapter().parse(path, source)

    assert result.ok
    found = {(item.name, item.kind, item.parent) for item in result.symbols}
    assert ("M", "table", None) in found
    assert ("setup", "method", "M") in found
    assert ("refresh", "method", "M") in found
    assert ("helper", "function", None) in found
    assert not any(item.name == "hidden" for item in result.symbols)


def test_lua_adapter_is_registered_for_lua_files(tmp_path):
    path = tmp_path / "plugin.lua"
    assert detect_adapter(path, default_adapters()).language == "lua"


def test_index_builds_one_symbol_catalog_for_python_and_lua(tmp_path):
    (tmp_path / "main.py").write_text(
        "class Engine:\n    def run(self):\n        return 1\n", encoding="utf-8"
    )
    (tmp_path / "init.lua").write_text(
        "local Engine = {}\nfunction Engine.run()\n return 1\nend\n", encoding="utf-8"
    )
    index = Index(tmp_path, tmp_path / ".nsoh-index.sqlite3")
    try:
        stats = index.update()
        catalog = index.symbol_catalog
        assert stats["files"] == 1
        assert any(item["language"] == "python" and item["name"] == "Engine"
                   for item in catalog.values())
        assert any(item["language"] == "lua" and item["name"] == "run"
                   for item in catalog.values())
    finally:
        index.close()
