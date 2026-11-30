from __future__ import annotations

import math
from collections import Counter


class BM25:
    def __init__(self, docs: dict[str, list[str]], k1: float = 1.4, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tf = {i: Counter(t) for i, t in docs.items()}
        self.len = {i: max(1, len(t)) for i, t in docs.items()}
        self.avg = sum(self.len.values()) / max(1, len(self.len))
        df: Counter = Counter()
        for c in self.tf.values():
            df.update(c.keys())
        n = len(docs)
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    def search(self, query: list[str], k: int = 10) -> list[tuple[str, float]]:
        q = [t for t in query if t in self.idf]
        scores: dict[str, float] = {}
        for i, c in self.tf.items():
            s = 0.0
            for t in q:
                f = c.get(t, 0)
                if f:
                    s += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * self.len[i] / self.avg))
            if s > 0:
                scores[i] = s
        return sorted(scores.items(), key=lambda kv: -kv[1])[:k]
