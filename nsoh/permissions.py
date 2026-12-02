"""Command approval policy (modelled on GitHub Copilot CLI): modes, allow/deny patterns, read-only auto-approval.

  mode ask   (default) read-only sandbox commands run; repo commands and anything else ask you
  mode auto  every command runs without asking (still subject to deny rules and the hard-deny list)
  mode plan  strictly read-only: nothing that changes state can run

Patterns: `shell` (all commands) · `shell(git)` / `shell(git push)` (command prefix) · `shell(git:*)` · `write`.
Catastrophic commands (rm -rf /, mkfs, fork bombs ...) are refused in every mode."""
from __future__ import annotations

import re
import shlex
from pathlib import Path

from .textio import read_json, write_json

HARD_DENY = [
    r"\brm\s+(-\w*\s+)*-\w*[rR]\w*\s+(-\w+\s+)*(/|/\*|~|~/|\$HOME|\$\{HOME\})(\s|$)",
    r"\bmkfs(\.\w+)?\b", r"\bdd\b[^|;&]*\bof=/dev/", r":\(\)\s*\{\s*:\|:&\s*\};:", r">\s*/dev/(sd|nvme|hd)\w*",
    r"\bchmod\s+-R\s+0?777\s+/(\s|$)", r"\b(shutdown|reboot|halt|poweroff)\b", r"\bgit\s+push\b.*--force(?!-with-lease)\s+\S*\s*(origin\s+)?(main|master)\b",
]
SAFE = {"ls", "dir", "cat", "head", "tail", "wc", "pwd", "echo", "which", "whoami", "date", "uname", "printenv", "grep", "egrep",
        "fgrep", "rg", "tree", "file", "stat", "du", "df", "uniq", "cut", "tr", "diff", "cmp", "basename", "dirname",
        "realpath", "readlink", "id", "hostname", "true", "false", "test", "[", "nproc", "free", "ps", "jq", "column", "nl", "less", "more", "md5sum", "sha1sum", "sha256sum"}
SAFE_GIT = {"status", "diff", "log", "show", "branch", "rev-parse", "ls-files", "blame", "remote", "describe", "shortlog",
            "grep", "ls-tree", "cat-file", "tag", "config", "stash"}          # `stash`/`branch`/`tag` only when listing (see below)
GIT_MUTATING_FLAGS = {"-d", "-D", "-m", "-M", "-c", "-C", "--delete", "--move", "--set-upstream-to", "push", "pop", "drop", "apply", "clear", "save", "set"}
SANDBOX_RUNNERS = [("pytest",), ("python", "-m", "pytest"), ("python3", "-m", "pytest"), ("ruff", "check"), ("ruff", "format", "--check"),
                   ("python", "--version"), ("python3", "--version"), ("pip", "list"), ("pip", "show"), ("pip", "freeze"),
                   ("python", "-m", "ruff", "check"), ("mypy",), ("python", "-m", "mypy")]
_SPLIT = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")


def segments(cmd: str) -> list[str]:
    return [s for s in _SPLIT.split(cmd.strip()) if s.strip()]


def _tokens(seg: str) -> list[str]:
    try:
        return shlex.split(seg)
    except ValueError:
        return seg.split()


def _strip_env(toks: list[str]) -> list[str]:
    while toks and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0]):
        toks = toks[1:]
    return toks


def is_readonly(cmd: str, where: str = "sandbox") -> bool:
    """Conservative: unknown means NOT read-only."""
    if re.search(r"[`]|\$\(|(?<![<>0-9&])>(?!&)|>>|\btee\b|<<", cmd):
        return False
    for seg in segments(cmd):
        t = _strip_env(_tokens(seg))
        if not t:
            continue
        head = t[0]
        # Environment expansion can inject options into otherwise-safe commands.
        # It therefore requires approval instead of receiving read-only auto-approval.
        if re.search(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[^}]+\})", seg):
            return False
        if head == "env":
            # Bare env only prints the environment. Arguments may launch another program.
            if len(t) == 1:
                continue
            return False
        if head == "sort":
            # sort output flags mutate files despite an otherwise read-only verb.
            if any(arg == "-o" or (arg.startswith("-o") and arg != "-o")
                   or arg == "--output" or arg.startswith("--output=")
                   for arg in t[1:]):
                return False
            continue
        if head in SAFE:
            continue
        if head == "sed" and "-i" not in " ".join(t) and "--in-place" not in t:
            continue
        if head == "find" and not re.search(r"-(exec|execdir|ok|okdir|delete|fprint\w*|fls)\b", seg):
            continue
        if head == "git":
            sub = next((x for x in t[1:] if not x.startswith("-")), "")
            if sub in SAFE_GIT and not (set(t[1:]) & GIT_MUTATING_FLAGS) and not (sub in ("config", "stash", "tag", "remote") and len(t) > 3):
                continue
            return False
        if where == "sandbox" and any(tuple(t[:len(r)]) == r for r in SANDBOX_RUNNERS):
            continue
        return False
    return True


def _spec_match(spec: str, kind: str, cmd: str) -> bool:
    m = re.fullmatch(r"(\w+)(?:\((.*)\))?", spec.strip())
    if not m or m.group(1) != kind:
        return False
    pat = (m.group(2) or "").strip()
    if not pat or pat == "*":
        return True
    pat = pat[:-2] if pat.endswith(":*") else pat
    want = pat.split()
    segs = segments(cmd) or [cmd]
    return all(_strip_env(_tokens(s))[:len(want)] == want for s in segs)


class Permissions:
    def __init__(self, path: Path | None = None, mode: str = "ask", ask=None, allow=(), deny=()):
        self.path, self.mode, self.ask = Path(path) if path else None, mode, ask
        self.allow: list[str] = list(allow)
        self.deny: list[str] = list(deny)
        self.session_allow: list[str] = []
        if self.path and self.path.exists():
            try:
                d = read_json(self.path, {})
                self.allow += [x for x in d.get("allow", []) if x not in self.allow]
                self.deny += [x for x in d.get("deny", []) if x not in self.deny]
            except (OSError, ValueError):
                pass

    def save(self):
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_json(self.path, {"allow": self.allow, "deny": self.deny}, indent=2)

    def add(self, spec: str, deny: bool = False, persist: bool = True):
        lst = self.deny if deny else self.allow
        if spec not in lst:
            lst.append(spec)
        if persist:
            self.save()

    # ------------------------------------------------------------ decision
    def decide(self, kind: str, cmd: str = "", where: str = "sandbox") -> tuple[str, str]:
        """-> ('allow'|'deny'|'ask', reason)"""
        if kind == "shell":
            for rx in HARD_DENY:
                if re.search(rx, cmd):
                    return "deny", "blocked: this command is destructive enough to be refused in every mode"
            if re.search(r"(^|[\s;&|])sudo\b", cmd) and not any(_spec_match(s, "shell", "sudo") for s in self.allow + self.session_allow):
                return "deny", "sudo is refused unless you explicitly /allow shell(sudo)"
        for spec in self.deny:
            if _spec_match(spec, kind, cmd):
                return "deny", f"denied by rule {spec}"
        ro = kind == "shell" and where == "sandbox" and is_readonly(cmd, where)
        if self.mode == "plan" and not ro:
            return "deny", "plan mode is read-only: nothing that changes state can run (use /mode ask or /mode auto)"
        if any(_spec_match(s, kind, cmd) for s in self.allow + self.session_allow):
            return "allow", "allowed by rule"
        if ro:
            return "allow", "read-only"
        if self.mode == "auto":
            return "allow", "auto mode"
        return "ask", "needs approval"

    def authorize(self, kind: str, cmd: str = "", where: str = "sandbox") -> tuple[bool, str]:
        d, why = self.decide(kind, cmd, where)
        if d != "ask":
            return d == "allow", why
        if self.ask is None:
            hint = "/allow shell(<cmd>)" if kind == "shell" else "/mode auto"
            return False, f"needs approval and no interactive user is attached (start nsoh with --allow-all-tools, or {hint})"
        ans = self.ask(kind, cmd, where)             # y | a | A | n | N
        first = (_strip_env(_tokens(segments(cmd)[0])) or [cmd])[0] if segments(cmd) else cmd
        if ans == "y":
            return True, "approved once"
        if ans == "a":
            rule = f"shell({first})" if kind == "shell" else kind
            self.session_allow.append(rule)
            return True, f"approved; {rule} allowed for this session"
        if ans == "A":
            self.mode = "auto"
            return True, "auto mode on for the rest of the session"
        if ans == "N":
            rule = f"shell({first})" if kind == "shell" else kind
            self.add(rule, deny=True, persist=False)
            return False, f"refused; {rule} denied for this session"
        return False, "refused by the user"
