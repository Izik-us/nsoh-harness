"""Adapter discovery and explicit capability reporting."""
from __future__ import annotations

from pathlib import Path

from .lua import LuaAdapter\nfrom .notebook import NotebookAdapter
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
            CAdapter(), CppAdapter(), MatlabAdapter(), LuaAdapter()]


def detect_adapter(path: str | Path, adapters=None):
    adapters = adapters or default_adapters()
    matches = [adapter for adapter in adapters if adapter.detects(path)]
    return matches[0] if len(matches) == 1 else None
