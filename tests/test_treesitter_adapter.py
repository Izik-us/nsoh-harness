from pathlib import Path
from types import ModuleType, SimpleNamespace
import importlib
import sys

import pytest

from nsoh.adapters.registry import default_adapters, detect_adapter
from nsoh.adapters.treesitter import TreeSitterAdapter, _pack
from nsoh.tools.builtin import language_symbols, read_symbol


class FakeFeature:
    STRUCTURE = "structure"
    SYMBOLS = "symbols"
    IMPORTS = "imports"
    DIAGNOSTICS = "diagnostics"


class FakeConfig:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


def test_tree_sitter_adapter_extracts_nested_symbols_without_download(tmp_path, monkeypatch):
    _pack.cache_clear()
    observed = {}

    class FakePack:
        @classmethod
        def new(cls):
            return cls()

        def has_parser(self, name):
            return name == "rust"

        def process(self, source, config):
            observed["source"] = source
            observed["config"] = config.kwargs
            return SimpleNamespace(
                structure=[
                    SimpleNamespace(
                        kind="Struct", name="Engine",
                        span=SimpleNamespace(start_line=1, end_line=3),
                        visibility="public", signature=None, doc_comment=None,
                        children=[
                            SimpleNamespace(
                                kind="Method", name="run",
                                span=SimpleNamespace(start_line=2, end_line=2),
                                visibility="public", signature="fn run(&self)",
                                doc_comment="Run the engine.", children=[],
                            )
                        ],
                    )
                ],
                imports=[SimpleNamespace(source="crate::core")],
                exports=[],
                diagnostics=[],
                metrics=SimpleNamespace(error_count=0),
            )

        def download(self, names):
            raise AssertionError("indexing must never download grammars")

    module = ModuleType("tree_sitter_language_pack")
    module.Pack = FakePack
    module.Feature = FakeFeature
    module.ProcessConfig = FakeConfig
    monkeypatch.setitem(sys.modules, "tree_sitter_language_pack", module)

    result = TreeSitterAdapter("rust", (".rs",)).parse(
        tmp_path / "main.rs", "pub struct Engine;\nimpl Engine { fn run(&self) {} }"
    )

    assert result.ok
    assert [(item.name, item.kind, item.lineno, item.end_lineno)
            for item in result.symbols] == [
        ("Engine", "struct", 2, 4),
        ("run", "method", 3, 3),
    ]
    assert result.symbols[1].parent == "Engine"
    assert result.data["imports"] == ["crate::core"]
    assert observed["config"]["language"] == "rust"


def test_tree_sitter_adapter_reports_missing_grammar_without_network(tmp_path, monkeypatch):
    _pack.cache_clear()

    class FakePack:
        @classmethod
        def new(cls):
            return cls()

        def has_parser(self, _name):
            return False

        def download(self, _names):
            raise AssertionError("indexing must not download")

    module = ModuleType("tree_sitter_language_pack")
    module.Pack = FakePack
    module.Feature = FakeFeature
    module.ProcessConfig = FakeConfig
    monkeypatch.setitem(sys.modules, "tree_sitter_language_pack", module)

    result = TreeSitterAdapter("go", (".go",)).parse(tmp_path / "main.go", "package main")

    assert result.ok and result.best_effort
    assert result.symbols == []
    assert "nsoh-ts-install go" in result.diagnostics[0]


def test_registry_detects_broad_language_families(tmp_path):
    _pack.cache_clear()
    cases = {
        "main.rs": "rust", "main.go": "go", "Main.java": "java",
        "Program.cs": "csharp", "Main.kt": "kotlin", "App.swift": "swift",
        "app.rb": "ruby", "index.php": "php", "analysis.R": "r",
        "model.jl": "julia", "query.sql": "sql", "script.sh": "bash",
        "app.ex": "elixir", "Main.hs": "haskell", "module.ml": "ocaml",
        "build.scala": "scala", "main.dart": "dart", "main.zig": "zig",
        "index.html": "html", "site.css": "css", "theme.scss": "scss",
        "config.json": "json", "config.jsonc": "jsonc", "config.yaml": "yaml", "config.toml": "toml",
        "document.xml": "xml", "README.md": "markdown", "README.mdx": "mdx", "schema.proto": "proto",
        "api.graphql": "graphql", "main.hcl": "hcl", "main.tf": "terraform", "flake.nix": "nix",
        "App.vue": "vue", "App.svelte": "svelte", "Dockerfile": "dockerfile",
        "Makefile": "make", "settings.ini": "ini",
        "solver.f90": "fortran", "design.vhd": "vhdl",
        "boot.asm": "asm", "tool.pm": "perl", "main.clj": "clojure",
        "server.erl": "erlang", "Core.fs": "fsharp",
        "build.gradle": "groovy", "contract.sol": "solidity", "rules.prolog": "prolog", "core.lisp": "commonlisp",
    }
    adapters = default_adapters()
    for filename, language in cases.items():
        adapter = detect_adapter(tmp_path / filename, adapters)
        assert adapter is not None, filename
        assert adapter.language == language, filename


def test_registered_tree_sitter_grammars_exist_in_installed_pack():
    pack_module = pytest.importorskip("tree_sitter_language_pack")
    Pack = pack_module.Pack

    _pack.cache_clear()
    pack = Pack.new()
    registered = [adapter for adapter in default_adapters()
                  if isinstance(adapter, TreeSitterAdapter)]
    missing = sorted({adapter.grammar for adapter in registered if not pack.has_language(adapter.grammar)})
    assert not missing, f"unavailable Tree-sitter grammar identifiers: {missing}"


def test_symbol_search_explains_when_optional_parser_is_not_available():
    ctx = SimpleNamespace(ws=SimpleNamespace(index=SimpleNamespace(
        symbol_catalog={},
        language_files={"main.rs": {
            "language": "rust",
            "capabilities": {"symbols": False},
            "diagnostics": ["Run nsoh-ts-install rust"],
        }},
    )))
    result = language_symbols({"path": "main.rs"}, ctx)
    assert result.ok
    assert "NOT RUN - parser unavailable" in result.output
    assert "nsoh-ts-install rust" in result.output


def test_language_symbol_output_contains_exact_cross_language_id():
    ctx = SimpleNamespace(ws=SimpleNamespace(index=SimpleNamespace(
        symbol_catalog={
            "lib.rs::rust_visible": {
                "id": "lib.rs::rust_visible", "file": "lib.rs", "language": "rust",
                "name": "rust_visible", "qualified_name": "rust_visible", "kind": "function",
                "lineno": 1, "end_lineno": 1, "source": "adapter",
            },
        },
        language_files={},
    )))
    result = language_symbols({"query": "rust_visible"}, ctx)
    assert result.ok
    assert "lib.rs::rust_visible [rust function] lib.rs:1" in result.output


def test_read_symbol_resolves_bare_cross_language_name(tmp_path):
    source = tmp_path / "lib.rs"
    source.write_text("pub fn rust_visible(x: i32) -> i32 { x + 1 }\n", encoding="utf-8")
    ctx = SimpleNamespace(
        ws=SimpleNamespace(
            sb=SimpleNamespace(path=tmp_path),
            con=SimpleNamespace(sensitive_excludes=()),
            index=SimpleNamespace(symbol_catalog={
                "lib.rs::rust_visible": {
                    "id": "lib.rs::rust_visible", "file": "lib.rs", "language": "rust",
                    "name": "rust_visible", "qualified_name": "rust_visible", "kind": "function",
                    "lineno": 1, "end_lineno": 1, "source": "adapter",
                },
            }),
        ),
    )
    result = read_symbol({"symbol": "rust_visible"}, ctx)
    assert result.ok
    assert "# lib.rs:1-1 [rust function rust_visible]" in result.output
    assert "pub fn rust_visible" in result.output


def test_real_cached_tree_sitter_parser_extracts_rust_declarations():
    pytest.importorskip("tree_sitter_language_pack")
    _pack.cache_clear()
    pack = _pack()
    if not pack.has_parser("rust"):
        pytest.skip("the CI polyglot job pre-installs the Rust grammar")
    result = TreeSitterAdapter("rust", (".rs",)).parse(
        Path("engine.rs"),
        "pub struct Engine;\\nimpl Engine { pub fn run(&self) -> i32 { 42 } }\\n",
    )
    assert result.ok, result.diagnostics
    assert any(symbol.name == "Engine" and symbol.kind == "struct" for symbol in result.symbols)
