"""Small common interface for language adapters."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class SymbolMetadata:
    name: str
    kind: str
    file: str
    lineno: int
    end_lineno: int
    parent: str | None = None
    metadata: dict = field(default_factory=dict)


@dataclass
class AdapterResult:
    ok: bool
    output: str = ""
    symbols: list[SymbolMetadata] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)
    data: object = None
    best_effort: bool = False    # no project configuration: a failure is advisory, not blocking


class LanguageAdapter:
    language = "unknown"
    extensions: tuple[str, ...] = ()

    def detects(self, path: str | Path) -> bool:
        return str(path).lower().endswith(tuple(ext.lower() for ext in self.extensions))

    def capabilities(self) -> dict[str, bool]:
        return {"parse": False, "symbols": False, "diagnostics": False,
                "format": False, "execute": False, "edit": False, "notebook": False}

    def unsupported(self, capability: str) -> AdapterResult:
        return AdapterResult(False, unsupported=[capability],
                             diagnostics=[f"{self.language} adapter does not support {capability}"])

    def parse(self, path: Path, text: str) -> AdapterResult:
        return self.unsupported("parse")

    def symbols(self, path: Path, text: str) -> list[SymbolMetadata]:
        result = self.parse(path, text)
        return result.symbols

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        return self.unsupported("diagnostics")

    def format(self, path: Path, text: str) -> AdapterResult:
        return self.unsupported("format")

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        return self.unsupported("execute")

    def edit(self, path: Path, operation: dict) -> AdapterResult:
        return self.unsupported("edit")
