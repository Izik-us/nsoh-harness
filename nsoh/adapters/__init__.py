"""Language adapter foundation."""
from .base import AdapterResult, LanguageAdapter, SymbolMetadata
from .lua import LuaAdapter\nfrom .notebook import NotebookAdapter
from .polyglot import (
           CAdapter,
           CppAdapter,
           JavaScriptAdapter,
           MatlabAdapter,
           TypeScriptAdapter,
)
from .python_adapter import PythonAdapter
from .registry import default_adapters, detect_adapter

__all__ = ["AdapterResult", "LanguageAdapter", "SymbolMetadata", "PythonAdapter", "LuaAdapter",
           "NotebookAdapter", "JavaScriptAdapter", "TypeScriptAdapter", "CAdapter",
           "CppAdapter", "MatlabAdapter", "default_adapters", "detect_adapter"]
