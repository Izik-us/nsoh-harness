"""Project 'constitution': invariants, protected paths, contracts. Lives in .nsoh/constitution.json."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..utilities.sensitive import DEFAULT_SENSITIVE_EXCLUDES
from ..utilities.textio import JSONFileError, read_json_strict, write_json


@dataclass
class Constitution:
    invariants: list = field(default_factory=list)
    protected_paths: list = field(default_factory=list)
    ignore: list = field(default_factory=list)
    entry_points: list = field(default_factory=list)
    contracts: list = field(default_factory=list)   # {name, cmd, applies_to:[globs], blocking, timeout}
    spec_files: list = field(default_factory=lambda: ["README.md"])
    notes: list = field(default_factory=list)
    known_failures: list = field(default_factory=list)   # pytest node ids tolerated (exact; prefix `glob:` for a pattern)
    sensitive_excludes: list = field(default_factory=list)
    unverified_ok: list = field(default_factory=lambda: ["*.md", "*.rst", "*.txt", "docs/*"])  # may change unexamined
    allow_test_edits: bool = False                       # let patches modify existing test files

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
        d = read_json_strict(f)              # a file that exists but does not parse stops the command
        if not isinstance(d, dict):
            raise JSONFileError(f"{f}: expected a JSON object at the top level, got {type(d).__name__}")
        kw = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        for k, v in kw.items():
            want = bool if k == "allow_test_edits" else list
            if not isinstance(v, want):
                raise JSONFileError(f"{f}: field {k!r} must be a {'boolean' if want is bool else 'list'}, "
                                    f"got {type(v).__name__} {str(v)[:60]!r}")
            if k == "contracts" and not all(isinstance(c, dict) and c.get("name") and c.get("cmd") for c in v):
                raise JSONFileError(f"{f}: each entry of 'contracts' must be an object with 'name' and 'cmd'")
        return cls(**kw)

    def save(self, repo):
        f = Path(repo) / ".nsoh" / "constitution.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        write_json(f, self.__dict__, indent=2)
