"""Adapter discovery and explicit capability reporting."""
from __future__ import annotations

from pathlib import Path

from .lua import LuaAdapter
from .treesitter import TreeSitterAdapter
from .notebook import NotebookAdapter
from .polyglot import (
    CAdapter,
    CppAdapter,
    JavaScriptAdapter,
    MatlabAdapter,
    TypeScriptAdapter,
)
from .python_adapter import PythonAdapter


def default_adapters():
    return [PythonAdapter(), NotebookAdapter(), JavaScriptAdapter(), TypeScriptAdapter(),
            CAdapter(), CppAdapter(), MatlabAdapter(), LuaAdapter(),
            TreeSitterAdapter("rust", (".rs",)),
            TreeSitterAdapter("go", (".go",)),
            TreeSitterAdapter("java", (".java",)),
            TreeSitterAdapter("csharp", (".cs",), grammar="c_sharp"),
            TreeSitterAdapter("kotlin", (".kt", ".kts")),
            TreeSitterAdapter("swift", (".swift",)),
            TreeSitterAdapter("ruby", (".rb",)),
            TreeSitterAdapter("php", (".php",)),
            TreeSitterAdapter("r", (".r",)),
            TreeSitterAdapter("julia", (".jl",)),
            TreeSitterAdapter("sql", (".sql",)),
            TreeSitterAdapter("bash", (".sh", ".bash", ".zsh")),
            TreeSitterAdapter("elixir", (".ex", ".exs")),
            TreeSitterAdapter("haskell", (".hs",)),
            TreeSitterAdapter("ocaml", (".ml", ".mli")),
            TreeSitterAdapter("scala", (".scala", ".sc")),
            TreeSitterAdapter("dart", (".dart",)),
            TreeSitterAdapter("zig", (".zig",)),
            TreeSitterAdapter("html", (".html", ".htm")),
            TreeSitterAdapter("css", (".css",)),
            TreeSitterAdapter("scss", (".scss",)),
            TreeSitterAdapter("json", (".json",)),
            TreeSitterAdapter("jsonc", (".jsonc",)),
            TreeSitterAdapter("yaml", (".yaml", ".yml")),
            TreeSitterAdapter("toml", (".toml",)),
            TreeSitterAdapter("xml", (".xml",)),
            TreeSitterAdapter("markdown", (".md", ".markdown")),
            TreeSitterAdapter("proto", (".proto",)),
            TreeSitterAdapter("graphql", (".graphql", ".gql")),
            TreeSitterAdapter("hcl", (".hcl", ".tf")),
            TreeSitterAdapter("nix", (".nix",)),
            TreeSitterAdapter("vue", (".vue",)),
            TreeSitterAdapter("svelte", (".svelte",)),
            TreeSitterAdapter("dockerfile", (".dockerfile",), filenames=("Dockerfile",)),
            TreeSitterAdapter("make", (".mk",), filenames=("Makefile", "GNUmakefile")),
            TreeSitterAdapter("cmake", (".cmake",), filenames=("CMakeLists.txt",)),
            TreeSitterAdapter("ini", (".ini", ".cfg")),
            TreeSitterAdapter("properties", (".properties",)),
            TreeSitterAdapter("csv", (".csv", ".tsv")),
            TreeSitterAdapter("latex", (".tex",)),
            TreeSitterAdapter("rst", (".rst",)),
            TreeSitterAdapter("mdx", (".mdx",), grammar="mdx"),
            TreeSitterAdapter("fortran", (".f", ".for", ".f90", ".f95", ".f03", ".f08")),
            TreeSitterAdapter("verilog", (".v", ".vh")),
            TreeSitterAdapter("systemverilog", (".sv", ".svh")),
            TreeSitterAdapter("vhdl", (".vhd", ".vhdl")),
            TreeSitterAdapter("asm", (".asm", ".s")),
            TreeSitterAdapter("perl", (".pm",)),
            TreeSitterAdapter("clojure", (".clj", ".cljs", ".cljc", ".edn")),
            TreeSitterAdapter("erlang", (".erl", ".hrl")),
            TreeSitterAdapter("fsharp", (".fs", ".fsi", ".fsx")),
            TreeSitterAdapter("powershell", (".ps1", ".psm1", ".psd1")),
            TreeSitterAdapter("groovy", (".groovy", ".gradle")),
            TreeSitterAdapter("solidity", (".sol",)),
            TreeSitterAdapter("prolog", (".prolog",)),
            TreeSitterAdapter("racket", (".rkt",)),
            TreeSitterAdapter("lisp", (".lisp", ".lsp")),
            TreeSitterAdapter("elm", (".elm",)),
            TreeSitterAdapter("purescript", (".purs",))]


def detect_adapter(path: str | Path, adapters=None):
    adapters = adapters or default_adapters()
    matches = [adapter for adapter in adapters if adapter.detects(path)]
    return matches[0] if len(matches) == 1 else None
