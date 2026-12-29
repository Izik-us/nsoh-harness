"""Turns a rejected edit into guidance a small model can act on.

A rejected edit is rolled back, so NOTHING the model wrote exists afterwards. Small models routinely keep believing the file
is there, retry the same edit word for word, or chase the wrong cause. This module (pure functions plus a tiny per-workspace
log) tells the model what happened to its edit, the one line that says why, what to do next, and escalates when the same
rejection repeats. It never changes what is accepted or rejected, only what the model is told.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_E_LINE = re.compile(r"^E\s+(.*\S)\s*$")
_ERROR_WORDS = re.compile(r"(Error|Exception|Failed|Failure)\b")


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def key_reason(output: str, limit: int = 450) -> str:
    """The one line that says why a pytest / contract run failed: the first `E  ...Error: message` line, else the first
    `E` line, else the last non-empty line."""
    lines = [l for l in (output or "").split("\n") if l.strip()]
    first_e = ""
    for l in lines:
        m = _E_LINE.match(l.strip())
        if m:
            if _ERROR_WORDS.search(m.group(1)):
                return _clip(m.group(1), limit)
            first_e = first_e or m.group(1)
    return _clip(first_e or (lines[-1] if lines else ""), limit)


def culprits(bad) -> list:
    """The verdicts that actually caused a rejection: real failures first; a harmless 'tests NOT RUN' next to them is noise."""
    real = [v for v in bad if v.status in ("FAILED", "ERROR")]
    return real or [v for v in bad if v.blocking] or list(bad)


def reason_of(bad) -> str:
    c = culprits(bad)
    return (key_reason(c[0].detail) if c[0].detail else c[0].summary) if c else ""


def signature(bad) -> str:
    """Stable identity of 'why this was rejected': failing check names plus their key reason with numbers blurred."""
    parts = []
    for v in culprits(bad):
        reason = key_reason(v.detail) if v.name in ("contracts", "tests") and v.detail else (v.summary or "")
        parts.append(f"{v.name}:{re.sub(r'[0-9]+', 'N', reason)[:160]}")
    return "|".join(parts)


@dataclass
class RejectionLog:
    counts: dict = field(default_factory=dict)       # (files, signature) -> how many times
    gone: dict = field(default_factory=dict)         # new file that was written, rejected and rolled back -> (times, reason)

    def rejected(self, files, sig: str, reason: str, new_files) -> int:
        key = (tuple(sorted(files)), sig)
        self.counts[key] = self.counts.get(key, 0) + 1
        for f in new_files:
            self.gone[f] = (self.gone.get(f, (0, ""))[0] + 1, reason)
        return self.counts[key]

    def accepted(self, files) -> None:
        for f in files:
            self.gone.pop(f, None)
        for k in [k for k in self.counts if set(k[0]) & set(files)]:
            del self.counts[k]


def footer(files, new_files, bad, count: int) -> str:
    """What the model must understand after a rejection. `files` = files the edit touched, `new_files` = the ones that do not
    exist now, `bad` = the failing verdicts, `count` = how many times this same rejection has happened."""
    lines = []
    kept = [f for f in files if f not in new_files]
    said = "NOT APPLIED: nothing you sent was written."
    if new_files:
        said += f" {', '.join(new_files)} {'does' if len(new_files) == 1 else 'do'} NOT exist (new file, write rolled back): do not read or edit {'it' if len(new_files) == 1 else 'them'}."
    if kept:
        said += f" {', '.join(kept)} {'is' if len(kept) == 1 else 'are'} exactly as before."
    lines.append(said)
    bad = culprits(bad)
    names = {v.name for v in bad}
    text = " ".join(f"{v.summary} {v.detail}" for v in bad)
    if "protected path" in text:
        lines.append("PROTECTED: the project constitution forbids editing that path. Do not retry it or look for a way around; "
                     "choose a different file, or call ask_user and name the path.")
    elif "contracts" in names:
        lines.append("A project contract rejected this edit. The reason (and any instruction) is shown above under [contracts]. "
                     "Do what it says; the same edit will be rejected again.")
    elif "syntax" in names:
        lines.append("Fix the syntax error (the offending lines are quoted above) and send the whole corrected content again; "
                     "check that every quote, bracket and triple-quoted string is closed.")
    elif "tests" in names:
        lines.append("A test failed. Read the failing assertion above and change the code or the test it names.")
    else:
        lines.append("Read the reasons above and fix exactly what they name.")
    if count == 2:
        lines.append("REPEATED REJECTION (2nd time for the same reason): sending the same kind of edit again fails the same way. "
                     "Change what you do, not just the wording.")
    elif count >= 3:
        lines.append(f"STOP: this has now been rejected {count} times for the same reason. Do NOT send this edit again. Do what the "
                     "reason above says, work on something different, or call ask_user and quote the reason.")
    return "\n".join(lines)


def gone_note(log, rel: str) -> str:
    """Appended to 'is not a file' errors: explains that the file is missing because the model's own write was rolled back."""
    entry = getattr(log, "gone", {}).get(rel) if log is not None else None
    if not entry:
        return ""
    times, reason = entry
    return (f"\nNOTE: {rel} does not exist because your write to it was REJECTED and rolled back ({times}x). "
            f"Last reason: {reason}")
