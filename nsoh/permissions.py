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
SAFE_GIT = {"status", "diff", "log", "show", "rev-parse", "ls-files", "blame", "describe", "shortlog",
            "grep", "ls-tree", "cat-file"}
SANDBOX_RUNNERS = [("pytest",), ("python", "-m", "pytest"), ("python3", "-m", "pytest"), ("ruff", "check"), ("ruff", "format", "--check"),
                   ("python", "--version"), ("python3", "--version"), ("pip", "list"), ("pip", "show"), ("pip", "freeze"),
                   ("python", "-m", "ruff", "check"), ("mypy",), ("python", "-m", "mypy")]

_SHELL_SEPARATORS = {"|", "&&", "||", ";"}
_SHELL_PUNCTUATION = set("();<>|&")
_LITERAL_MASK = {char: chr(0xE000 + i) for i, char in enumerate("();<>|&")}
_MASK_LITERAL = {value: key for key, value in _LITERAL_MASK.items()}


def _mask_quoted_punctuation(command: str) -> str:
    """Protect quoted/escaped shell punctuation before shlex exposes punctuation tokens."""
    out = []
    quote = None
    i = 0
    while i < len(command):
        char = command[i]
        if quote == "'":
            if char == "'":
                quote = None
                out.append(char)
            else:
                out.append(_LITERAL_MASK.get(char, char))
            i += 1
            continue
        if quote == '"':
            if char == '"':
                quote = None
                out.append(char)
                i += 1
                continue
            if char == "\\" and i + 1 < len(command):
                nxt = command[i + 1]
                out.extend((char, _LITERAL_MASK.get(nxt, nxt)))
                i += 2
                continue
            out.append(_LITERAL_MASK.get(char, char))
            i += 1
            continue
        if char == "\\" and i + 1 < len(command):
            nxt = command[i + 1]
            out.extend((char, _LITERAL_MASK.get(nxt, nxt)))
            i += 2
            continue
        if char in ("'", '"'):
            quote = char
        out.append(char)
        i += 1
    if quote is not None:
        raise ValueError("unclosed shell quote")
    return "".join(out)


def _parse_command(cmd: str) -> tuple[list[list[str]], list[str], bool] | None:
    """Tokenize shell syntax without evaluating it.

    The result is (command segments, accepted separators, unsafe syntax). This is
    deliberately not a shell parser: any operator outside the supported separator
    set is retained as unsafe and therefore cannot receive read-only approval.
    """
    if not isinstance(cmd, str):
        return None
    unsafe = any(char in cmd for char in ("$", chr(96), "\n", "\r"))
    if any(mask in cmd for mask in _MASK_LITERAL):
        unsafe = True
    try:
        masked = _mask_quoted_punctuation(cmd)
        lexer = shlex.shlex(masked, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        raw_tokens = list(lexer)
    except ValueError:
        return None

    parsed = []
    operators = []
    current = []
    for raw in raw_tokens:
        literal = any(mask in raw for mask in _MASK_LITERAL)
        token = "".join(_MASK_LITERAL.get(char, char) for char in raw)
        if not literal and token in _SHELL_SEPARATORS:
            if not current:
                return None
            parsed.append(current)
            operators.append(token)
            current = []
        else:
            if not literal and any(char in token for char in _SHELL_PUNCTUATION):
                unsafe = True
            current.append(token)
    if not current:
        return None
    parsed.append(current)
    return parsed, operators, unsafe


def segments(cmd: str) -> list[str]:
    parsed = _parse_command(cmd)
    if parsed is None:
        return []
    return [shlex.join(segment) for segment in parsed[0]]


def _tokens(seg: str) -> list[str]:
    try:
        return shlex.split(seg, posix=True)
    except ValueError:
        return []


def _strip_env(toks: list[str]) -> list[str]:
    while toks and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0]):
        toks = toks[1:]
    return toks


def _command_name(token: str) -> str:
    return token.replace("\\", "/").rsplit("/", 1)[-1].casefold()


def _has_option(args: list[str], exact: set[str], prefixes: tuple[str, ...] = ()) -> bool:
    return any(arg in exact or any(arg.startswith(prefix) for prefix in prefixes) for arg in args)


def _uniq_writes_output(args: list[str]) -> bool:
    takes_value = {"-f", "-s", "-w", "--skip-fields", "--skip-chars", "--check-chars"}
    positional = []
    skip_next = False
    for index, arg in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if arg in takes_value:
            skip_next = True
        elif arg == "--":
            positional.extend(args[index + 1:])
            break
        elif arg.startswith("-") and arg != "-":
            continue
        else:
            positional.append(arg)
    return len(positional) > 1


def _readonly_git(args: list[str]) -> bool:
    if not args or args[0] not in SAFE_GIT:
        return False
    options = args[1:]
    if _has_option(options, {"--output", "-o"}, ("--output=", "-o")):
        return False
    if _has_option(options, {"--open-files-in-pager", "-O"}, ("--open-files-in-pager=", "-O")):
        return False
    if _has_option(options, {"--ext-diff"}, ("--ext-diff=",)):
        return False
    return True


def is_readonly(cmd: str, where: str = "sandbox") -> bool:
    """Conservative: unknown syntax or commands never receive read-only approval."""
    parsed = _parse_command(cmd)
    if parsed is None:
        return False
    command_segments, _operators, unsafe = parsed
    if unsafe:
        return False

    for raw_tokens in command_segments:
        tokens = _strip_env(raw_tokens)
        if not tokens:
            return False
        head = _command_name(tokens[0])
        args = tokens[1:]
        if head == "rg":
            if _has_option(args, {"--pre"}, ("--pre=",)):
                return False
            continue
        if head == "sort":
            if _has_option(args, {"-o", "--output"}, ("-o", "--output=",
                                                       "--compress-program", "--compress-program=")):
                return False
            continue
        if head == "tree":
            if _has_option(args, {"-o", "--output", "--output-file"}, ("-o", "--output=",
                                                                         "--output-file=")):
                return False
            continue
        if head == "uniq":
            if _uniq_writes_output(args):
                return False
            continue
        if head == "git":
            if _readonly_git(args):
                continue
            return False
        if head == "find":
            if not any(arg in {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fls"}
                       or arg.startswith("-fprint") for arg in args):
                continue
            return False
        if head in SAFE:
            continue
        if where == "sandbox" and any(tuple(tokens[:len(runner)]) == runner for runner in SANDBOX_RUNNERS):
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
