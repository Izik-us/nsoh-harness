"""Compress noisy test/traceback output into the few lines a small model can actually use."""
from __future__ import annotations

import re

from ..memory.episodic import error_sig  # re-export convenience
from ..util import clip

__all__ = ["compress_output", "error_sig", "failed_ids", "pytest_passed_count"]


def failed_ids(text: str) -> list[str]:
    return sorted(set(re.findall(r"^(?:FAILED|ERROR) (\S+)", text, re.M)))


def compress_output(text: str, max_chars: int = 12000) -> str:
    lines = text.split("\n")
    keep: list[str] = []
    for l in lines:
        if l.startswith("E ") or l.startswith(">") or re.match(r"^\w*(Error|Exception|Warning|Failure)\b.*", l) or l.startswith("FAILED") or l.startswith("ERROR"):
            keep.append(l.rstrip())
        elif re.match(r'^\s*File "', l) and "site-packages" not in l and "/usr/lib" not in l:
            keep.append(l.strip())
        elif re.match(r"^[\w/\.\-]+\.py:\d+: ", l):
            keep.append(l.strip())
        elif re.match(r"^=+ .*(passed|failed|error)", l):
            keep.append(l.strip())
    seen, out = set(), []
    for l in keep:
        if l not in seen:
            seen.add(l)
            out.append(l)
    if not out:
        if len(text.strip()) <= max_chars:
            return text.strip()
        out = [l for l in lines if l.strip()][-12:]
    return clip("\n".join(out[-30:]), max_chars)


def pytest_passed_count(text: str) -> int:
    """Return the passed count from pytest's terminal summary, or zero if absent."""
    matches = re.findall(r"(?<!\d)(\d+)\s+passed\b", text, flags=re.IGNORECASE)
    return int(matches[-1]) if matches else 0
