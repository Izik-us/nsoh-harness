"""Language adapter foundation."""
from .base import AdapterResult, LanguageAdapter, SymbolMetadata
from .registry import default_adapters, detect_adapter
from .python_adapter import PythonAdapter
from .notebook import NotebookAdapter
from .polyglot import JavaScriptAdapter, TypeScriptAdapter, CAdapter, CppAdapter, MatlabAdapter

__all__ = ["AdapterResult", "LanguageAdapter", "SymbolMetadata", "PythonAdapter",
           "NotebookAdapter", "JavaScriptAdapter", "TypeScriptAdapter", "CAdapter",
           "CppAdapter", "MatlabAdapter", "default_adapters", "detect_adapter"]
