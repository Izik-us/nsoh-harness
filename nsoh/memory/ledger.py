"""Working memory: a fact ledger. Facts carry provenance (which tool/step, which file hashes) and go STALE when files
change. Facts and learned RELATIONSHIPS (A calls B ...) persist across messages, sessions and restarts."""
from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..utilities.textio import JSONFileError, read_json_strict, write_json


@dataclass
class Fact:
    id: int
    text: str
    source: str
    files: dict = field(default_factory=dict)   # path -> sha at the time the fact was established
    ts: float = 0.0
    stale: bool = False
    kind: str = "fact"                          # fact | relation
    data: dict = field(default_factory=dict)    # relations: {"a": symbol id, "b": symbol id} -> re-checkable against the call graph


def _tok(t: str) -> set:
    return set(re.findall(r"[a-z0-9_]{3,}", t.lower()))


class FactLedger:
    def __init__(self, cap: int = 600, path=None):
        self.facts: list[Fact] = []
        self.cap, self._n = cap, 0
        self.path = Path(path) if path else None
        if self.path and self.path.exists():
            self.load()

    # ------------------------------------------------------------ persistence
    def load(self):
        d = read_json_strict(self.path)     # never silently start empty: the next save would overwrite the file
        try:
            facts = [Fact(**f) for f in d.get("facts", [])]
            n = max([int(d.get("n", 0))] + [int(f.id) for f in facts])
        except (AttributeError, ValueError, TypeError) as e:
            raise JSONFileError(f"{self.path}: unexpected fact ledger contents ({type(e).__name__}: {e}); "
                                "fix or remove the file") from e
        self.facts, self._n = facts, n

    def save(self):
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.path, {"n": self._n, "facts": [asdict(f) for f in self.facts]})

    def clear(self):
        self.facts.clear()
        self.save()

    # ------------------------------------------------------------ core
    def add(self, text: str, source: str, files: dict | None = None, kind: str = "fact", data: dict | None = None) -> Fact | None:
        text = text.strip()[:400]
        if not text or any(f.text == text and not f.stale for f in self.facts):
            return None
        self._n += 1
        f = Fact(self._n, text, source, dict(files or {}), time.time(), False, kind, dict(data or {}))
        self.facts.append(f)
        if len(self.facts) > self.cap:                       # drop stale facts first, then the oldest
            stale = next((x for x in self.facts if x.stale), None)
            self.facts.remove(stale or self.facts[0])
        return f

    def invalidate(self, index, graph=None) -> int:
        """Mark facts whose source files changed as stale. A learned RELATIONSHIP (A uses B) is not simply dropped: it is
        re-checked against the current call graph and survives if the edge still exists."""
        n = 0
        for f in self.facts:
            if f.stale or not any((index.files.get(p) is None) or index.files[p].sha != sha for p, sha in f.files.items()):
                continue
            a, b = f.data.get("a"), f.data.get("b")
            if graph is not None and a and b and a in index.symbols and b in index.symbols and b in graph.callees(a):
                f.files = {p: index.files[p].sha for p in f.files if p in index.files}      # still true: re-anchor to the new hashes
                continue
            f.stale, n = True, n + 1
        return n

    def relevant(self, query: str, k: int = 8, kind: str | None = None) -> list[Fact]:
        q = _tok(query)
        live = [f for f in self.facts if not f.stale and (kind is None or f.kind == kind)]
        overlap = {f.id: len(q & _tok(f.text)) for f in live}
        if not any(overlap.values()):   # no query words, or a content-free follow-up ("what did we learn?"): recent
            return sorted(live, key=lambda f: -f.id)[:k]
        top = max((f.id for f in live), default=1) or 1
        scored = sorted((f for f in live if overlap[f.id] > 0),   # relevance first; recency (normalised) breaks ties
                        key=lambda f: -(overlap[f.id] + 0.5 * f.id / top))
        return scored[:k]

    def render(self, query: str, k: int = 8, max_chars: int = 12000, kind: str | None = None) -> str:
        out = "\n".join(f"- {f.text}  ({f.source})" for f in self.relevant(query, k, kind))
        stale = sum(1 for f in self.facts if f.stale and (kind is None or f.kind == kind))
        if stale:
            out += f"\n- [{stale} earlier item(s) invalidated because files changed]"
        return out[:max_chars]
