from nsoh.adapters.lua import LuaAdapter
from nsoh.adapters.registry import default_adapters, detect_adapter
from types import SimpleNamespace

from nsoh.index.store import Index
from nsoh.tools.builtin import list_symbols, read_symbol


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
    ranges = {item.name: (item.lineno, item.end_lineno, item.metadata["end_known"])
              for item in result.symbols if item.kind in {"function", "method"}}
    assert ranges == {"setup": (3, 5, True), "refresh": (6, 8, True), "helper": (9, 11, True)}
    assert not any(item.name == "hidden" for item in result.symbols)


def test_lua_adapter_is_registered_for_lua_files(tmp_path):
    path = tmp_path / "plugin.lua"
    assert detect_adapter(path, default_adapters()).language == "lua"


def test_index_builds_one_symbol_catalog_for_python_and_lua(tmp_path):
    (tmp_path / "main.py").write_text(
        "class Engine:\\n    def run(self):\\n        return 1\\n", encoding="utf-8"
    )
    (tmp_path / "init.lua").write_text(
        'local foo = require("foo.bar")\\nlocal Engine = {}\\nfunction Engine.run()\\n return 1\\nend\\n',
        encoding="utf-8"
    )
    (tmp_path / "foo").mkdir()
    (tmp_path / "foo" / "bar.lua").write_text("return {}\\n", encoding="utf-8")
    index = Index(tmp_path, tmp_path / ".nsoh-index.sqlite3")
    try:
        stats = index.update()
        catalog = index.symbol_catalog
        assert stats["files"] == 1
        assert any(item["language"] == "python" and item["name"] == "Engine"
                   for item in catalog.values())
        assert any(item["language"] == "lua" and item["name"] == "run"
                   for item in catalog.values())
        assert any(edge["source"] == "init.lua" and edge["specifier"] == "foo.bar"
                   and edge["target"] == "foo/bar.lua" for edge in index.language_dependencies)
    finally:
        index.close()


def test_lua_adapter_masks_short_and_long_comments_and_strings(tmp_path):
    source = """-- function hidden_comment() end
local short = "function hidden_string() end"
local long = [==[
function hidden_long_string() end
]==]
--[=[ function hidden_long_comment() end ]=]
local M = {}
function M.visible()
    return short
end
"""
    result = LuaAdapter().parse(tmp_path / "mask.lua", source)
    names = {item.name for item in result.symbols}
    assert "M" in names
    assert "visible" in names
    assert not names.intersection({
        "hidden_comment", "hidden_string", "hidden_long_string", "hidden_long_comment"
    })


def test_read_and_list_symbols_work_for_non_python_catalog_entries(tmp_path):
    source = """local M = {}
function M.setup(opts)
    return opts
end
"""
    path = tmp_path / "init.lua"
    path.write_text(source, encoding="utf-8")
    index = Index(tmp_path, tmp_path / ".nsoh-index.sqlite3")
    try:
        index.update()
        ctx = SimpleNamespace(
            ws=SimpleNamespace(
                index=index,
                book=SimpleNamespace(list=lambda path, query, limit: ([], 0)),
                sb=SimpleNamespace(path=tmp_path),
                con=SimpleNamespace(sensitive_excludes=()),
            )
        )
        symbol_id = "init.lua::M.setup"
        listed = list_symbols({"query": "setup"}, ctx)
        assert listed.ok and symbol_id in listed.output
        read = read_symbol({"symbol": symbol_id}, ctx)
        assert read.ok
        assert "function M.setup(opts)" in read.output
        assert "return opts" in read.output
        assert "lua method M.setup" in read.output
    finally:
        index.close()


def test_lua_adapter_tracks_nested_block_ranges(tmp_path):
    source = """function M.deep()
    if true then
        do
            local function nested()
                return 1
            end
        end
    end
    repeat
        local ready = true
    until ready
end
"""
    result = LuaAdapter().parse(tmp_path / "nested.lua", source)
    ranges = {item.name: (item.lineno, item.end_lineno)
              for item in result.symbols if item.kind in {"function", "method"}}
    assert ranges == {"deep": (1, 12), "nested": (4, 6)}
