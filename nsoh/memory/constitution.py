"""Project 'constitution': invariants, protected paths, contracts. Lives in .nsoh/constitution.json."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..sensitive import DEFAULT_SENSITIVE_EXCLUDES
from ..textio import read_json, write_json


@dataclass
class Constitution:
    invariants: list = field(default_factory=list)
    protected_paths: list = field(default_factory=list)
    ignore: list = field(default_factory=list)
    entry_points: list = field(default_factory=list)
    contracts: list = field(default_factory=list)   # {name, cmd, applies_to:[globs], blocking, timeout}
    spec_files: list = field(default_factory=lambda: ["README.md"])
    notes: list = field(default_factory=list)
    known_failures: list = field(default_factory=list)   # pytest node-id globs tolerated (needs weights/network...)
    sensitive_excludes: list = field(default_factory=list)

    def __post_init__(self):
        configured = self.sensitive_excludes if isinstance(self.sensitive_excludes, list) else []
        self.sensitive_excludes = list(dict.fromkeys(
            [*DEFAULT_SENSITIVE_EXCLUDES, *(p for p in configured if isinstance(p, str) and p.strip())]
        ))

    @classmethod
    def load(cls, repo) -> "Constitution":
        f = Path(repo) / ".nsoh" / "constitution.json"
        if not f.exists():
            return cls()
        d = read_json(f, {})
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    def save(self, repo):
        f = Path(repo) / ".nsoh" / "constitution.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        write_json(f, self.__dict__, indent=2)
