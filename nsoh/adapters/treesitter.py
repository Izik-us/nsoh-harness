"""Optional Tree-sitter-backed adapters for a broad set of languages.

The adapter never downloads grammars during repository indexing. Users explicitly
install/cache grammars with the nsoh-ts-install command.
"""
from __future__ import annotations

import argparse
import importlib
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from .base import AdapterResult, LanguageAdapter, SymbolMetadata


@lru_cache(maxsize=1)
def _pack():
    pack_module = cast(Any, importlib.import_module("tree_sitter_language_pack"))
    Pack = pack_module.Pack
    return Pack.new()


def _value(obj, name: str, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


class TreeSitterAdapter(LanguageAdapter):
    """Shared parser-backed adapter; each registered instance selects one grammar."""

    def __init__(self, language: str, extensions: tuple[str, ...], grammar: str | None = None,
                 filenames: tuple[str, ...] = ()):
        self.language = language
        self.extensions = extensions
        self.grammar = grammar or language
        self.filenames = tuple(name.casefold() for name in filenames)

    def detects(self, path: str | Path) -> bool:
        return Path(path).name.casefold() in self.filenames or super().detects(path)

    def _runtime(self):
        try:
            pack_module = cast(Any, importlib.import_module("tree_sitter_language_pack"))
            Feature = pack_module.Feature
            ProcessConfig = pack_module.ProcessConfig
        except ImportError:
            return None, None, None
        try:
            pack = _pack()
        except Exception:
            return None, Feature, ProcessConfig
        return pack, Feature, ProcessConfig

    def capabilities(self) -> dict[str, bool]:
        pack, _, _ = self._runtime()
        return {
            "parse": bool(pack and pack.has_parser(self.grammar)),
            "symbols": bool(pack and pack.has_parser(self.grammar)),
            "diagnostics": bool(pack and pack.has_parser(self.grammar)),
            "format": False, "execute": False, "edit": False, "notebook": False,
        }

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        result = self.parse(path, text)
        if not result.ok:
            return result
        if result.best_effort:
            return AdapterResult(False, result.output, diagnostics=result.diagnostics,
                                 unsupported=result.unsupported, data=result.data)
        return AdapterResult(True, result.output, diagnostics=result.diagnostics, data=result.data)

    def parse(self, path: Path, text: str) -> AdapterResult:
        pack, feature, config_type = self._runtime()
        if pack is None:
            return AdapterResult(
                True, "NOT RUN - optional tree-sitter-language-pack dependency is unavailable",
                diagnostics=["Install NSOH with the optional polyglot extra on Python 3.11+"],
                unsupported=["parse", "symbols"], best_effort=True,
            )
        # This is deliberately cache-only. Indexing must remain deterministic and offline.
        if not pack.has_parser(self.grammar):
            return AdapterResult(
                True, f"NOT RUN - {self.grammar} grammar is not cached",
                diagnostics=[f"Run nsoh-ts-install {self.grammar} to install this grammar"],
                unsupported=["parse", "symbols"], best_effort=True,
            )
        assert feature is not None and config_type is not None
        try:
            config = config_type(
                language=self.grammar,
                features=[feature.STRUCTURE, feature.SYMBOLS, feature.IMPORTS, feature.DIAGNOSTICS],
            )
            parsed = pack.process(text, config)
        except Exception as exc:
            return AdapterResult(
                False, diagnostics=[f"Tree-sitter {self.grammar} parse failed: {type(exc).__name__}: {exc}"]
            )

        symbols: list[SymbolMetadata] = []

        def fallback_name(signature: str) -> str:
            patterns = {
                "julia": r"\b(?:function|macro)\s+([A-Za-z_]\w*)",
                "haskell": r"(?m)^([A-Za-z_]\w*)\s+[^=]*=",
                "ocaml": r"(?m)\blet\s+(?:rec\s+)?([A-Za-z_]\w*)",
                "fortran": r"(?im)^\s*(?:program|subroutine|function)\s+([A-Za-z_]\w*)",
                "verilog": r"(?m)\bmodule\s+([A-Za-z_]\w*)",
                "vhdl": r"(?i)\bentity\s+([A-Za-z_]\w*)",
                "asm": r"(?m)^([A-Za-z_.$][\w.$]*)\s*:",
                "perl": r"(?m)\bsub\s+([A-Za-z_]\w*)",
                "clojure": r"\(defn\s+([A-Za-z_][\w.!?*-]*)",
                "erlang": r"(?m)^([a-z][A-Za-z0-9_]*)\s*\(",
                "fsharp": r"(?m)\b(?:type|member)\s+(?:_?\.\s*)?([A-Za-z_]\w*)",
                "prolog": r"(?m)^([a-z][A-Za-z0-9_]*)\s*\(",
                "commonlisp": r"\(defun\s+([A-Za-z_][\w.!?*-]*)",
                "purescript": r"(?m)^([A-Za-z_]\w*)\s*(?:::[^=]+)?=",
            }
            match = re.search(patterns.get(self.language, r"(?!x)x"), signature)
            return match.group(1) if match else ""

        def visit(items, parent: str | None = None):
            for item in items or ():
                name = str(_value(item, "name", "") or "")
                if not name:
                    name = fallback_name(str(_value(item, "signature", "") or ""))
                raw_kind = _value(item, "kind", "symbol")
                if isinstance(raw_kind, dict):
                    raw_kind = raw_kind.get("Other") or next(iter(raw_kind.values()), "symbol")
                raw_kind = getattr(raw_kind, "value", raw_kind)
                kind = str(raw_kind).lower().replace(" ", "_")
                span = _value(item, "span")
                start = int(_value(span, "start_line", 0)) + 1 if span is not None else 1
                end = int(_value(span, "end_line", start - 1)) + 1 if span is not None else start
                if name:
                    metadata = {
                        "qualified_name": f"{parent}::{name}" if parent else name,
                        "language": self.language,
                        "visibility": _value(item, "visibility"),
                        "signature": _value(item, "signature"),
                        "doc_comment": _value(item, "doc_comment"),
                        "parser": "tree-sitter-language-pack",
                        "end_known": span is not None,
                    }
                    metadata = {key: value for key, value in metadata.items() if value is not None}
                    symbols.append(SymbolMetadata(
                        name, kind, str(path), start, max(start, end),
                        parent=parent, metadata=metadata,
                    ))
                children = _value(item, "children", ())
                visit(children, f"{parent}::{name}" if parent and name else name or parent)

        visit(_value(parsed, "structure", ()))
        if not symbols:
            fallback_patterns = {
                "haskell": (r"(?m)^([A-Za-z_]\w*)\s+[^=]*=", "function"),
                "ocaml": (r"(?m)\blet\s+(?:rec\s+)?([A-Za-z_]\w*)", "function"),
                "fortran": (r"(?im)^\s*(?:program|subroutine|function)\s+([A-Za-z_]\w*)", "function"),
                "verilog": (r"(?m)\bmodule\s+([A-Za-z_]\w*)", "module"),
                "vhdl": (r"(?i)\bentity\s+([A-Za-z_]\w*)", "entity"),
                "asm": (r"(?m)^([A-Za-z_.$][\w.$]*)\s*:", "label"),
                "perl": (r"(?m)\bsub\s+([A-Za-z_]\w*)", "function"),
                "clojure": (r"\(defn\s+([A-Za-z_][\w.!?*-]*)", "function"),
                "erlang": (r"(?m)^([a-z][A-Za-z0-9_]*)\s*\(", "function"),
                "fsharp": (r"(?m)\b(?:type|member)\s+(?:_?\.\s*)?([A-Za-z_]\w*)", "type"),
                "prolog": (r"(?m)^([a-z][A-Za-z0-9_]*)\s*\(", "predicate"),
                "commonlisp": (r"\(defun\s+([A-Za-z_][\w.!?*-]*)", "function"),
                "purescript": (r"(?m)^([A-Za-z_]\w*)\s*(?:::[^=]+)?=", "function"),
                "html": (r"(?i)<([A-Za-z][\w.-]*)", "element"),
                "css": (r"(?m)(?:^|})\s*([^@/{][^{}]*?)\s*\{", "selector"),
                "scss": (r"(?m)(?:^|})\s*([^@/{][^{}]*?)\s*\{", "selector"),
                "json": (r'"([^"]+)"\s*:', "key"),
                "jsonc": (r'"([^"]+)"\s*:', "key"),
                "yaml": (r"(?m)^\s*([A-Za-z_][\w.-]*)\s*:", "key"),
                "xml": (r"(?i)<([A-Za-z_][\w.-]*)", "element"),
                "markdown": (r"(?m)^#{1,6}\s+(.+)$", "heading"),
                "hcl": (r"(?m)^([A-Za-z_]\w*)\s*\{", "block"),
                "nix": (r"(?m)(?:^|[{;]\s*)([A-Za-z_]\w*)\s*=", "attribute"),
                "vue": (r"<([A-Z][\w.-]*)", "component"),
                "svelte": (r"<([A-Z][\w.-]*)", "component"),
                "dockerfile": (r"(?m)^([A-Z]+)\s+", "instruction"),
                "make": (r"(?m)^([A-Za-z_./%-]+)\s*:", "target"),
                "ini": (r"(?m)^\s*\[([^\]]+)\]", "section"),
                "properties": (r"(?m)^([A-Za-z_][\w.-]*)\s*=", "key"),
                "rst": (r"(?m)^(.+)\n(?:={3,}|-{3,}|~{3,})$", "heading"),
            }
            pattern_kind = fallback_patterns.get(self.language)
            if pattern_kind:
                pattern, kind = pattern_kind
                for match in re.finditer(pattern, text):
                    line = text.count("\n", 0, match.start()) + 1
                    name = match.group(1)
                    symbols.append(SymbolMetadata(
                        name, kind, str(path), line, line,
                        metadata={"qualified_name": name, "language": self.language,
                                  "parser": "tree-sitter-language-pack-fallback",
                                  "end_known": False},
                    ))
            if self.language == "toml":
                for match in re.finditer(r"(?m)^\s*(?:\[([^\]]+)\]|([A-Za-z_]\w*)\s*=)", text):
                    name = match.group(1) or match.group(2)
                    kind = "section" if match.group(1) else "key"
                    line = text.count("\n", 0, match.start()) + 1
                    symbols.append(SymbolMetadata(
                        name, kind, str(path), line, line,
                        metadata={"qualified_name": name, "language": self.language,
                                  "parser": "tree-sitter-language-pack-fallback", "end_known": False},
                    ))
            if self.language == "proto":
                for match in re.finditer(r"(?m)\b(message|enum|service|rpc)\s+([A-Za-z_]\w*)", text):
                    name = match.group(2)
                    line = text.count("\n", 0, match.start()) + 1
                    symbols.append(SymbolMetadata(
                        name, match.group(1), str(path), line, line,
                        metadata={"qualified_name": name, "language": self.language,
                                  "parser": "tree-sitter-language-pack-fallback", "end_known": False},
                    ))
            if self.language == "graphql":
                for match in re.finditer(r"(?m)\b(type|interface|enum|input)\s+([A-Za-z_]\w*)", text):
                    name = match.group(2)
                    line = text.count("\n", 0, match.start()) + 1
                    symbols.append(SymbolMetadata(
                        name, match.group(1), str(path), line, line,
                        metadata={"qualified_name": name, "language": self.language,
                                  "parser": "tree-sitter-language-pack-fallback", "end_known": False},
                    ))
            if self.language == "terraform":
                for match in re.finditer(r'(?m)\bresource\s+"([^"]+)"\s+"([^"]+)"', text):
                    name = match.group(2)
                    line = text.count("\n", 0, match.start()) + 1
                    symbols.append(SymbolMetadata(
                        name, "resource", str(path), line, line,
                        metadata={"qualified_name": name, "language": self.language,
                                  "parser": "tree-sitter-language-pack-fallback", "end_known": False},
                    ))
            if self.language == "csv":
                delimiter = "\t" if Path(path).suffix.lower() == ".tsv" else ","
                first = text.splitlines()[0] if text.splitlines() else ""
                for column in first.split(delimiter):
                    name = column.strip()
                    if name:
                        symbols.append(SymbolMetadata(
                            name, "column", str(path), 1, 1,
                            metadata={"qualified_name": name, "language": self.language,
                                      "parser": "tree-sitter-language-pack-fallback", "end_known": False},
                        ))
            if self.language == "latex":
                for match in re.finditer(r"(?m)\\(section|subsection|chapter|subsubsection)\s*\{([^}]*)\}", text):
                    name = match.group(2).strip()
                    line = text.count("\n", 0, match.start()) + 1
                    symbols.append(SymbolMetadata(
                        name, match.group(1), str(path), line, line,
                        metadata={"qualified_name": name, "language": self.language,
                                  "parser": "tree-sitter-language-pack-fallback", "end_known": False},
                    ))
            if self.language == "mdx":
                for match in re.finditer(r"(?m)^#{1,6}\s+(.+)$", text):
                    name = match.group(1).strip()
                    line = text.count("\n", 0, match.start()) + 1
                    symbols.append(SymbolMetadata(
                        name, "heading", str(path), line, line,
                        metadata={"qualified_name": name, "language": self.language,
                                  "parser": "tree-sitter-language-pack-fallback", "end_known": False},
                    ))
            if self.language in {"vue", "svelte"}:
                for match in re.finditer(r"(?m)\b(?:function\s+)?([A-Za-z_]\w*)\s*\([^)]*\)\s*\{", text):
                    name = match.group(1)
                    line = text.count("\n", 0, match.start()) + 1
                    symbols.append(SymbolMetadata(
                        name, "function", str(path), line, line,
                        metadata={"qualified_name": name, "language": self.language,
                                  "parser": "tree-sitter-language-pack-fallback", "end_known": False},
                    ))
                for match in re.finditer(r"(?i)<([A-Z][\w.-]*)", text):
                    name = match.group(1)
                    line = text.count("\n", 0, match.start()) + 1
                    symbols.append(SymbolMetadata(
                        name, "component", str(path), line, line,
                        metadata={"qualified_name": name, "language": self.language,
                                  "parser": "tree-sitter-language-pack-fallback", "end_known": False},
                    ))
            if self.language == "groovy":
                for pattern, kind in (
                    (r"(?m)\b(?:class|interface|trait|enum)\s+([A-Za-z_]\w*)", "class"),
                    (r"(?m)\bdef\s+([A-Za-z_]\w*)\s*\(", "function"),
                ):
                    for match in re.finditer(pattern, text):
                        line = text.count("\n", 0, match.start()) + 1
                        name = match.group(1)
                        symbols.append(SymbolMetadata(
                            name, kind, str(path), line, line,
                            metadata={"qualified_name": name, "language": self.language,
                                      "parser": "tree-sitter-language-pack-fallback",
                                      "end_known": False},
                        ))
        metrics = _value(parsed, "metrics")
        error_count = int(_value(metrics, "error_count", 0) or 0)
        diagnostics = []
        for diagnostic in _value(parsed, "diagnostics", ()) or ():
            message = _value(diagnostic, "message", None) or str(diagnostic)
            diagnostics.append(str(message)[:500])
        if error_count and not diagnostics:
            diagnostics.append(f"Tree-sitter reported {error_count} syntax error(s)")
        imports = []
        for item in _value(parsed, "imports", ()) or ():
            source = (_value(item, "source") or _value(item, "path")
                      or _value(item, "module") or _value(item, "name"))
            if source:
                imports.append(str(source))
        data = {"imports": imports, "exports": _value(parsed, "exports", ()) or (),
                "error_count": error_count}
        symbols.sort(key=lambda symbol: (symbol.lineno, symbol.end_lineno, symbol.name))
        return AdapterResult(
            True, f"Tree-sitter parsed {self.grammar}",
            symbols=symbols, diagnostics=diagnostics, data=data, best_effort=bool(error_count),
        )


def install_grammars(languages: list[str]) -> int:
    """Explicitly download and cache selected grammars; never called by indexing."""
    pack, _, _ = TreeSitterAdapter("unused", ())._runtime()
    if pack is None:
        raise RuntimeError("Install the optional dependency first: pip install -e '.[polyglot]'")
    return int(pack.download(languages))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Install Tree-sitter grammars for NSOH (explicit network action)")
    parser.add_argument("languages", nargs="+", help="grammar names, e.g. rust go java")
    args = parser.parse_args(argv)
    count = install_grammars(args.languages)
    print(f"Installed or already cached {count} grammar(s): {', '.join(args.languages)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
