"""Dynamic Graph-of-Thought: a typed, budgeted reasoning graph the HARNESS maintains and the model edits via ops.

Nodes: goal / subgoal / hypothesis / evidence / action / result. Evidence moves hypothesis scores; refuted
hypotheses cascade-block their open descendants and are shown as 'do not revisit'. The harness (not the model)
chooses the FOCUS node, prunes, merges near-duplicates, and enforces provenance on evidence.
"""
from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field

from ..llm.client import validate

KINDS = ("goal", "subgoal", "hypothesis", "evidence", "action", "result")
ADD_KINDS = ("subgoal", "hypothesis", "action", "result")
STATUSES = ("open", "supported", "refuted", "done", "blocked")
_PREFIX = {"goal": "g", "subgoal": "s", "hypothesis": "h", "evidence": "e", "action": "a", "result": "r"}
GRAPH_SCHEMA = {
    "type": "array",
    "maxItems": 6,
    "items": {
        "anyOf": [
            {"type": "object", "required": ["op", "kind", "text"],
             "properties": {"op": {"type": "string", "enum": ["add"]},
                            "kind": {"type": "string", "enum": list(ADD_KINDS)},
                            "text": {"type": "string"}, "parent": {"type": "string"},
                            "score": {"type": "number"}},
             "additionalProperties": False},
            {"type": "object", "required": ["op", "id", "status"],
             "properties": {"op": {"type": "string", "enum": ["status"]},
                            "id": {"type": "string"},
                            "status": {"type": "string", "enum": list(STATUSES)}},
             "additionalProperties": False},
            {"type": "object", "required": ["op", "id", "stance", "text", "source"],
             "properties": {"op": {"type": "string", "enum": ["evidence"]},
                            "id": {"type": "string"},
                            "stance": {"type": "string", "enum": ["supports", "refutes"]},
                            "text": {"type": "string"}, "source": {"type": "integer"}},
             "additionalProperties": False},
        ]
    },
}


@dataclass
class Node:
    id: str
    kind: str
    text: str
    status: str = "open"
    score: float = 0.5
    parents: list = field(default_factory=list)
    step: int = 0
    sources: list = field(default_factory=list)


def _tok(t: str) -> set:
    return set(re.findall(r"[a-z0-9_]{3,}", t.lower()))


def _jac(a: str, b: str) -> float:
    x, y = _tok(a), _tok(b)
    return len(x & y) / len(x | y) if x | y else 0.0


_NEG = re.compile(r"\b(?:not|no|never|without|cannot|none|nor|neither)\b|n't\b")


def _negations(t: str) -> set:
    return {"not" if w in ("n't", "cannot") else w for w in _NEG.findall(t.lower().replace("\u2019", "'"))}


class ThoughtGraph:
    MAX_NODES = 36

    def __init__(self, goal: str):
        self.nodes: dict[str, Node] = {}
        self._n: dict[str, int] = {}
        self.turn_nodes: list[str] = []
        self.changes: list[tuple] = []          # what the last apply_ops() changed (for live display)
        self.root = self._new("goal", goal[:300], [], 1.0, 0)

    # ---------------------------------------------------------- persistence / multi-turn
    def to_json(self) -> dict:
        return {"n": self._n, "root": self.root.id, "turn_nodes": self.turn_nodes,
                "nodes": [asdict(n) for n in self.nodes.values()],
                "limit": self.limit, "refuted_stubs": list(self.refuted_stubs)}

    @property
    def limit(self) -> int:
        return getattr(self, "_limit", self.MAX_NODES)

    @property
    def refuted_stubs(self) -> list:
        if not hasattr(self, "_stubs"):
            self._stubs = []
        return self._stubs

    @classmethod
    def from_json(cls, d: dict) -> "ThoughtGraph":
        g = cls.__new__(cls)
        g.nodes = {n["id"]: Node(**n) for n in d["nodes"]}
        g._n, g.turn_nodes, g.changes = dict(d.get("n", {})), list(d.get("turn_nodes", [])), []
        g.root = g.nodes[d["root"]]
        g._limit = max(cls.MAX_NODES, int(d.get("limit", cls.MAX_NODES)))
        g._stubs = list(d.get("refuted_stubs", []))
        return g

    def new_turn(self, task: str, step: int = 0) -> Node:
        """A new user message extends the SAME graph: hypotheses, refutations and evidence from earlier turns survive."""
        for tid in self.turn_nodes:
            if tid in self.nodes and self.nodes[tid].status == "open":
                self.nodes[tid].status = "done"
        self.root.text = task[:300]
        node = self.add("subgoal", f"user: {task}", [self.root.id], 1.0, step)
        node.status, node.score = "open", 1.0
        if node.id not in self.turn_nodes:
            self.turn_nodes.append(node.id)
        return node

    def _new(self, kind, text, parents, score, step, source=None) -> Node:
        p = _PREFIX[kind]
        self._n[p] = self._n.get(p, 0) + 1
        node = Node(f"{p}{self._n[p]}", kind, text, "open", score, list(parents), step, [source] if source is not None else [])
        self.nodes[node.id] = node
        return node

    def add(self, kind: str, text: str, parents=None, score: float = 0.5, step: int = 0, source=None) -> Node:
        if kind not in ADD_KINDS:
            raise ValueError(f"bad kind {kind!r}")
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            raise ValueError("score must be a finite number")
        text = (text or "").strip()[:240]
        if not text:
            raise ValueError("empty text")
        parents = list(parents or [self.root.id])
        missing = [p for p in parents if p not in self.nodes]
        if missing:
            raise ValueError(f"unknown parent id(s): {', '.join(map(str, missing))}")
        for n in self.nodes.values():                       # merge near-duplicates instead of growing the graph
            if n.kind == kind and _jac(n.text, text) >= 0.75 and _negations(n.text) == _negations(text):
                for parent in parents:
                    if parent != n.id and parent not in n.parents:
                        n.parents.append(parent)
                if source is not None:
                    if source not in n.sources:
                        n.sources.append(source)
                self.changes.append(("merge", n))
                return n
        self._make_room(set(parents))
        node = self._new(kind, text, parents, max(0.0, min(1.0, score)), step, source)
        self.changes.append(("add", node))
        return node

    def _make_room(self, protect: set):
        """Evict before adding. When nothing can be evicted safely the limit grows: an addition is never rejected."""
        while len(self.nodes) >= self.limit:
            if not self._evict(protect):
                self._limit = self.limit + 4
                break

    def _evict(self, protect=frozenset()) -> bool:
        """Oldest evidence and completed nodes go first; a refuted hypothesis goes last and leaves a short stub so the
        record of what not to revisit survives. Protected nodes (the one receiving evidence, the parents of the node
        being added) and the root are never evicted."""
        def oldest(n):
            return (n.step, int(n.id[1:]) if n.id[1:].isdigit() else 0)
        movable = [n for n in self.nodes.values() if n.id != self.root.id and n.id not in protect]
        closable = [n for n in movable if n.kind in ("evidence", "result") or n.status in ("done", "blocked")]
        refuted = [n for n in movable if n.status == "refuted"]
        if closable:
            victim = min(closable, key=oldest)
        elif refuted:
            victim = min(refuted, key=oldest)
            self.refuted_stubs.append(f"{victim.id} {victim.text[:70]}")
            del self.refuted_stubs[:-20]
        else:
            return False
        for child in self.nodes.values():
            if victim.id in child.parents:
                child.parents = [p for p in child.parents if p != victim.id]
                for parent in victim.parents or [self.root.id]:
                    if parent not in child.parents and parent != child.id:
                        child.parents.append(parent)
        self.turn_nodes = [n for n in self.turn_nodes if n != victim.id]
        self.nodes.pop(victim.id)
        return True

    def descendants(self, nid: str) -> list[Node]:
        out, frontier = [], [nid]
        while frontier:
            cur = frontier.pop()
            for n in self.nodes.values():
                if cur in n.parents and n not in out:
                    out.append(n)
                    frontier.append(n.id)
        return out

    def set_status(self, nid: str, status: str):
        if nid not in self.nodes or status not in STATUSES:
            raise ValueError(f"bad status op {nid}/{status}")
        n = self.nodes[nid]
        n.status = status
        self.changes.append(("status", n))
        if status == "refuted":
            for d in self.descendants(nid):
                if d.status == "open":
                    d.status = "blocked"
        elif status == "supported":
            n.score = max(n.score, 0.85)

    def evidence(self, hyp: str, stance: str, text: str, step: int, source) -> Node:
        if hyp not in self.nodes or self.nodes[hyp].kind != "hypothesis":
            raise ValueError(f"{hyp} is not a hypothesis")
        if stance not in ("supports", "refutes"):
            raise ValueError("stance must be supports|refutes")
        if isinstance(source, bool) or not isinstance(source, int) or not (1 <= source <= step):
            raise ValueError("evidence needs `source`: the step number of the tool result it comes from")
        h = self.nodes[hyp]
        text = (text or "").strip()[:240]
        if not text:
            raise ValueError("evidence text cannot be empty")
        status = "supported" if stance == "supports" else "refuted"
        for existing in self.nodes.values():
            if (existing.kind == "evidence" and existing.parents == [hyp] and existing.text == text
                    and existing.status == status and source in existing.sources):
                return existing
        self._make_room({hyp})
        e = self._new("evidence", text, [hyp], 0.5, step, source)
        e.status = status
        self.changes.append(("evidence", h, stance, e, source))
        h.score = max(0.0, min(1.0, h.score + (0.2 if stance == "supports" else -0.35)))
        if h.score <= 0.1:
            self.set_status(hyp, "refuted")
        elif h.score >= 0.85:
            h.status = "supported"
        return e

    def _restore(self, snapshot: dict, original_nodes: dict[str, Node]) -> None:
        restored = self.from_json(snapshot)
        nodes = {}
        for nid, saved in restored.nodes.items():
            node = original_nodes.get(nid, saved)
            node.__dict__.update(asdict(saved))
            nodes[nid] = node
        self.nodes = nodes
        self._n = restored._n
        self.turn_nodes = restored.turn_nodes
        self._limit, self._stubs = restored._limit, restored._stubs
        self.changes = []
        self.root = nodes[restored.root.id]

    def frontier(self) -> list[Node]:
        return sorted((n for n in self.nodes.values() if n.status == "open" and n.kind in ("hypothesis", "subgoal", "action")),
                      key=lambda n: (-n.score, n.id))

    def focus(self) -> Node | None:
        f = self.frontier()
        return f[0] if f else None

    def apply_ops(self, ops, step: int) -> list[str]:
        self.changes = []
        if ops is None:
            return []
        if not isinstance(ops, list):
            return ["graph batch rejected: operations must be an array"]
        if len(ops) > 6:
            return ["graph batch rejected: at most 6 operations are allowed"]
        schema_errors = validate(ops, GRAPH_SCHEMA)
        if schema_errors:
            unknown = next((op.get("op") for op in ops
                            if isinstance(op, dict) and op.get("op") not in {"add", "evidence", "status"}), None)
            if unknown is not None:
                return [f"graph batch rejected atomically: unknown graph op {unknown!r}"]
            return ["graph batch rejected atomically: " + "; ".join(schema_errors[:3])]
        before = self.to_json()
        original_nodes = dict(self.nodes)

        def resolve(ref: str) -> str:
            if ref != "FOCUS":
                return ref
            focus = self.focus()
            return focus.id if focus is not None else self.root.id

        for op in ops:
            try:
                if not isinstance(op, dict):
                    raise TypeError("operation must be an object")
                k = op.get("op")
                if k == "add":
                    if set(op) - {"op", "kind", "text", "parent", "score"}:
                        raise ValueError("add contains unsupported fields")
                    parent = op.get("parent")
                    if "parent" in op and not isinstance(parent, str):
                        raise TypeError("parent must be a node id string")
                    score = op.get("score", 0.5)
                    self.add(op["kind"], op["text"], [resolve(parent)] if parent else None, score, step)
                elif k == "status":
                    if set(op) - {"op", "id", "status"}:
                        raise ValueError("status contains unsupported fields")
                    if op["status"] in ("supported", "refuted") and not any(
                            n.kind == "evidence" and op["id"] in n.parents and n.status == op["status"]
                            for n in self.nodes.values()):
                        raise ValueError(f"{op['status']} is derived from attached evidence: attach evidence "
                                         f"to {op['id']} first (status may set open, done or blocked)")
                    self.set_status(resolve(op["id"]), op["status"])
                elif k == "evidence":
                    if set(op) - {"op", "id", "stance", "text", "source"}:
                        raise ValueError("evidence contains unsupported fields")
                    self.evidence(resolve(op["id"]), op.get("stance", ""), op.get("text", ""), step,
                                  op.get("source"))
                else:
                    raise ValueError(f"unknown graph op {k!r}")
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError) as e:
                self._restore(before, original_nodes)
                return [f"graph batch rejected atomically: {e}"]
        return []

    def render(self, max_chars: int = 120000) -> str:
        by = lambda st, kinds=None: [n for n in self.nodes.values() if n.status == st and (kinds is None or n.kind in kinds)]
        f = self.focus()
        lines = [f"GOAL: {self.root.text}"]
        if f:
            lines.append(f"FOCUS (work on this next): {f.id} [{f.score:.2f}] {f.kind}: {f.text}")
        rest = [n for n in self.frontier() if f is None or n.id != f.id]
        if rest:
            lines.append("OPEN: " + " | ".join(f"{n.id}[{n.score:.2f}] {n.text[:80]}" for n in rest[:5]))
        sup = by("supported", ("hypothesis", "subgoal"))
        if sup:
            lines.append("SUPPORTED: " + " | ".join(f"{n.id} {n.text[:80]}" for n in sup[:4]))
        ref = [f"{n.id} {n.text[:70]}" for n in by("refuted", ("hypothesis", "subgoal"))] + self.refuted_stubs[::-1]
        if ref:
            lines.append("REFUTED (do not revisit): " + " | ".join(ref[:8]))
        ev = [n for n in self.nodes.values() if n.kind == "evidence"][-4:]
        if ev:
            lines.append("EVIDENCE: " + " | ".join(f"{n.parents[0]}{'+' if n.status == 'supported' else '-'} {n.text[:70]} (step {n.sources[0] if n.sources else '?'})" for n in ev))
        out = "\n".join(lines)
        return out if len(out) <= max_chars else out[:max_chars] + "…"
