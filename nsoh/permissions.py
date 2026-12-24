"""Command approval policy (modelled on GitHub Copilot CLI): modes, allow/deny patterns, read-only auto-approval.

  mode ask   (default) read-only sandbox commands run; repo commands and anything else ask you
  mode auto  every command runs without asking (still subject to deny rules and the hard-deny list)
  mode plan  strictly read-only: nothing that changes state can run

Patterns: `shell` (all commands) · `shell(git)` / `shell(git push)` (command prefix) · `shell(git:*)` · `write`.
Catastrophic commands (rm -rf /, mkfs, fork bombs ...) are refused in every mode.

Commands are tokenized the way the shell does it (quotes are literal, operators are separate tokens), so the rules
look at command names and arguments, never at raw text."""
from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from urllib.parse import urlsplit

from .textio import read_json, write_json

SAFE = {"ls", "dir", "cat", "head", "tail", "wc", "pwd", "echo", "which", "whoami", "date", "uname", "grep", "egrep",
        "fgrep", "rg", "tree", "file", "stat", "du", "df", "uniq", "cut", "tr", "diff", "cmp", "basename", "dirname",
        "realpath", "readlink", "id", "hostname", "true", "false", "test", "[", "nproc", "free", "ps", "jq", "column", "nl", "less", "more", "md5sum", "sha1sum", "sha256sum",
        "sort"}
SAFE_GIT = {"status", "diff", "log", "show", "rev-parse", "ls-files", "blame", "describe", "shortlog",
            "grep", "ls-tree", "cat-file"}
SANDBOX_RUNNERS = [("pytest",), ("python", "-m", "pytest"), ("python3", "-m", "pytest"), ("ruff", "check"), ("ruff", "format", "--check"),
                   ("python", "--version"), ("python3", "--version"), ("pip", "list"), ("pip", "show"), ("pip", "freeze"),
                   ("python", "-m", "ruff", "check"), ("mypy",), ("python", "-m", "mypy")]

_OP_CHARS = frozenset("|&;<>()")
_OPERATORS = ("&>>", "<<<", "<<-", ";;&", "&&", "||", "|&", ">>", "<<", "<&", ">&", "&>", ">|", "<>", ";;", ";&",
              "|", "&", ";", "<", ">", "(", ")")
SEPARATORS = frozenset({"|", "&&", "||", ";"})
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_FORK_BOMB = re.compile(r":\(\)\s*\{\s*:\|:&\s*\};:")
# wrapper programs that run another program; value: their short options that take a separate value
_WRAPPERS = {"env": "uCSP", "command": "", "builtin": "", "exec": "a", "xargs": "IiLlnPsdEa", "nohup": "", "time": "fo",
             "nice": "n", "timeout": "sk", "sudo": "ugChpUrtD", "doas": "uC", "stdbuf": "ioe", "ionice": "cnp", "setsid": ""}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}


def tokenize(cmd: str) -> list[tuple[str, str]]:
    """Split a command into ('word', text) and ('op', operator) tokens the way the shell does.

    Quoted text is literal (a quoted `>` or `&` is part of a word, not an operator); quotes are removed.
    Newlines become ('op', '\\n'). Raises ValueError on unbalanced quotes or a trailing backslash."""
    toks: list[tuple[str, str]] = []
    cur: list[str] | None = None
    i, n = 0, len(cmd)

    def flush():
        nonlocal cur
        if cur is not None:
            toks.append(("word", "".join(cur)))
            cur = None

    while i < n:
        ch = cmd[i]
        if ch in " \t":
            flush()
            i += 1
        elif ch in "\n\r":
            flush()
            toks.append(("op", "\n"))
            i += 1
        elif ch in _OP_CHARS:
            flush()
            op = next(o for o in _OPERATORS if cmd.startswith(o, i))
            toks.append(("op", op))
            i += len(op)
        else:
            if cur is None:
                cur = []
            if ch == "'":
                j = cmd.find("'", i + 1)
                if j < 0:
                    raise ValueError("unbalanced single quote")
                cur.append(cmd[i + 1:j])
                i = j + 1
            elif ch == '"':
                i += 1
                while True:
                    if i >= n:
                        raise ValueError("unbalanced double quote")
                    c = cmd[i]
                    if c == '"':
                        i += 1
                        break
                    if c == "\\" and i + 1 < n and cmd[i + 1] in '$`"\\\n':
                        cur.append(cmd[i + 1])
                        i += 2
                        continue
                    cur.append(c)
                    i += 1
            elif ch == "\\":
                if cur and re.match(r"^[A-Za-z]:", "".join(cur)):
                    cur.append(ch)
                    i += 1
                elif i + 1 >= n:
                    raise ValueError("trailing backslash")
                else:
                    cur.append(cmd[i + 1])
                    i += 2
            else:
                cur.append(ch)
                i += 1
    flush()
    return toks


def _parse(cmd: str) -> tuple[list[list[str]], list[str]] | None:
    """-> (word lists split on | && || ;, every other operator seen), or None when the command cannot be tokenized."""
    try:
        toks = tokenize(cmd)
    except ValueError:
        return None
    segs: list[list[str]] = []
    cur: list[str] = []
    other: list[str] = []
    for kind, text in toks:
        if kind == "op" and text in SEPARATORS:
            if cur:
                segs.append(cur)
            cur = []
        elif kind == "op":
            other.append(text)
        else:
            cur.append(text)
    if cur:
        segs.append(cur)
    return segs, other


def segments(cmd: str) -> list[str]:
    parsed = _parse(cmd)
    if parsed is None:
        return [cmd.strip()] if cmd.strip() else []
    return [shlex.join(s) for s in parsed[0]]


def _strip_env(toks: list[str]) -> list[str]:
    while toks and _ASSIGN.match(toks[0]):
        toks = toks[1:]
    return toks


# ------------------------------------------------------------------ read-only classifier
def _opt(args: list[str], shorts: str = "", longs: tuple = ()) -> bool:
    """True if any of the options is present: separate or attached value, inside a short-option cluster, or as an
    unambiguous abbreviation of a long option (GNU getopt accepts those)."""
    for a in args:
        if a.startswith("--"):
            name = a.split("=", 1)[0]
            if len(name) > 2 and any(lo.startswith(name) for lo in longs):
                return True
        elif a.startswith("-") and len(a) > 1 and any(c in a[1:] for c in shorts):
            return True
    return False


def _uniq_writes(args: list[str]) -> bool:
    pos, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a in ("-f", "-s", "-w"):
            skip = True
        elif not a.startswith("-") or a == "-":
            pos.append(a)
    return len(pos) > 1                       # the second positional argument is an output file


_FORBIDDEN = {
    "sort": lambda a: _opt(a, "o", ("--output", "--compress-program")),
    "tree": lambda a: _opt(a, "o", ("--output",)),
    "rg": lambda a: _opt(a, "", ("--pre",)),
    "uniq": _uniq_writes,
    "less": lambda a: _opt(a, "oO", ("--log-file", "--LOG-FILE")) or any(x.startswith("+") for x in a),
    "file": lambda a: _opt(a, "C", ("--compile",)),
    "ps": lambda a: any(not x.startswith("-") and "e" in x for x in a),     # BSD `ps e` prints process environments
    "hostname": lambda a: any(not x.startswith("-") for x in a) or _opt(a, "F", ("--file",)),
    "date": lambda a: _opt(a, "s", ("--set",)),
}
_GIT_FORBIDDEN = ("--output", "--open-files-in-pager", "--ext-diff")


def _outside(arg: str) -> bool:
    """An argument that names something outside the working directory: absolute, ~-relative or with a `..` part."""
    vals = [arg]
    if "=" in arg:
        vals.append(arg.split("=", 1)[1])
    if arg.startswith("-") and not arg.startswith("--") and len(arg) > 2:
        vals.append(arg[2:])
    for v in vals:
        if v.startswith(("/", "~", "\\")) or re.match(r"^[A-Za-z]:[\\/]", v) or ".." in re.split(r"[\\/]", v):
            return True
    return False


def _safe_segment(t: list[str], where: str) -> bool:
    head, args = t[0], t[1:]
    if head == "git":
        if args[:1] == ["--no-pager"]:
            args = args[1:]
        return bool(args) and args[0] in SAFE_GIT and not _opt(args[1:], "O", _GIT_FORBIDDEN)
    if head == "find":
        return not any(re.fullmatch(r"-(exec|execdir|ok|okdir|delete|fprint\w*|fls)", a) for a in args)
    if head in SAFE:
        check = _FORBIDDEN.get(head)
        return check is None or not check(args)
    return where == "sandbox" and any(tuple(t[:len(r)]) == r for r in SANDBOX_RUNNERS)


def is_readonly(cmd: str, where: str = "sandbox") -> bool:
    """Conservative: unknown means NOT read-only."""
    if re.search(r"[$`\n\r]", cmd):           # expansion and substitution can do anything; newlines hide commands
        return False
    parsed = _parse(cmd)
    if parsed is None:
        return False
    segs, other = parsed
    if other:                                  # &, redirects, parentheses, process substitution ...
        return False
    for t in segs:
        if _ASSIGN.match(t[0]):                # PAGER=, GIT_EXTERNAL_DIFF=, LD_PRELOAD= change what actually runs
            return False
        if any(_outside(a) for a in t[1:]):    # files outside the sandbox (keys, /etc, ~/.ssh ...) need approval
            return False
        if not _safe_segment(t, where):
            return False
    return True


# ------------------------------------------------------------------ deny matching (hard-deny, sudo, deny rules)
def _unwrap(words: list[str]) -> tuple[list[str], list[str]]:
    """Look through env/command/xargs/nohup/time/sudo ... -> (wrapper names seen, real command with base-name head)."""
    seen: list[str] = []
    w = _strip_env(list(words))
    while w:
        head = os.path.basename(w[0])
        if head not in _WRAPPERS:
            break
        seen.append(head)
        vals, i = _WRAPPERS[head], 1
        while i < len(w) and w[i].startswith("-") and w[i] != "-":
            a = w[i]
            i += 1
            if a == "--":
                break
            if not a.startswith("--") and len(a) == 2 and a[1] in vals:
                i += 1
        w = w[i:]
        if head == "env":
            w = _strip_env(w)
        elif head == "timeout" and w:
            w = w[1:]                           # the duration
    if w:
        w = [os.path.basename(w[0])] + w[1:]
    return seen, w


def _commands(cmd: str, depth: int = 0) -> tuple[list[tuple[list[str], list[str]]], list[str]]:
    """Every command the shell would run, including inside $(...), `...`, sh -c '...' and eval.
    -> ([(wrappers seen, real command words)], redirect targets)."""
    try:
        toks = tokenize(cmd)
    except ValueError:
        rough = cmd.replace('"', " ").replace("'", " ")
        toks = [("op" if t[0] in _OP_CHARS else "word", t) for t in re.findall(r"[|&;()<>]+|[^\s|&;()<>]+", rough)]
    segs: list[list[str]] = [[]]
    redirs: list[str] = []
    pending = False
    for kind, text in toks:
        if kind == "op" and ("<" in text or ">" in text):
            pending = True
        elif kind == "op":
            segs.append([])
        elif pending:
            redirs.append(text)
            pending = False
        else:
            segs[-1].append(text)
    out: list[tuple[list[str], list[str]]] = []
    for seg in segs:
        if not seg:
            continue
        seen, w = _unwrap(seg)
        out.append((seen, w))
        if depth < 4 and w and w[0] in _SHELLS:
            idx = next((k for k, a in enumerate(w[1:], 1) if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", a)), None)
            if idx is not None and idx + 1 < len(w):
                inner, r = _commands(w[idx + 1], depth + 1)
                out += inner
                redirs += r
        if depth < 4 and w and w[0] == "eval":
            inner, r = _commands(" ".join(w[1:]), depth + 1)
            out += inner
            redirs += r
    if depth < 4:
        for a, b in re.findall(r"\$\(([^()]*)\)|`([^`]*)`", cmd):
            inner, r = _commands(a or b, depth + 1)
            out += inner
            redirs += r
    return out, redirs


def _norm_target(a: str) -> str:
    home = os.path.expanduser("~").replace("\\", "/").rstrip("/") or "/"
    t = a
    if t == "~" or t.startswith("~/"):
        t = home + t[1:]
    for v in ("${HOME}", "$HOME"):
        if t.startswith(v):
            t = home + t[len(v):]
    t = t.replace("\\", "/")
    while t.endswith("/*") or (t.endswith("/") and len(t) > 1
                               and not re.fullmatch(r"[A-Za-z]:/", t)):
        t = t[:-2] if t.endswith("/*") else t[:-1]
    if not t:
        t = "/"
    return os.path.normpath(t).replace("\\", "/") if t.startswith("/") else t


def _is_root_or_home(a: str) -> bool:
    t = _norm_target(a)
    home = os.path.expanduser("~").replace("\\", "/").rstrip("/") or "/"
    return (t in ("/", "//", os.path.normpath(home).replace("\\", "/"))
            or bool(re.fullmatch(r"[A-Za-z]:/", t)))


def _positionals(args: list[str]) -> list[str]:
    out, rest = [], False
    for a in args:
        if rest or not a.startswith("-") or a == "-":
            out.append(a)
        elif a == "--":
            rest = True
    return out


def _recursive(args: list[str], letters: str) -> bool:
    return any(a == "--recursive" or (a.startswith("-") and not a.startswith("--") and any(c in a[1:] for c in letters))
               for a in args if a != "--")


def hard_deny(cmd: str) -> str | None:
    """Reason a command is catastrophic enough to be refused in every mode, else None."""
    if _FORK_BOMB.search(cmd):
        return "fork bomb"
    cmds, redirs = _commands(cmd)
    if any(re.match(r"/dev/(sd|nvme|hd|xvd|vd|mmcblk)", r) for r in redirs):
        return "writes to a raw disk device"
    for _seen, w in cmds:
        if not w:
            continue
        name, args = w[0], w[1:]
        if name in ("shutdown", "reboot", "halt", "poweroff") or (
                name == "systemctl" and any(a in ("poweroff", "reboot", "halt") for a in args)):
            return "shuts the machine down"
        if name == "mkfs" or name.startswith("mkfs."):
            return "formats a file system"
        if name == "dd" and any(a.startswith("of=/dev/") for a in args):
            return "writes to a raw device"
        if name == "rm" and _recursive(args, "rR") and any(_is_root_or_home(a) for a in _positionals(args)):
            return "recursively deletes the root or home directory"
        if name in ("chmod", "chown", "chgrp") and _recursive(args, "R") and any(_norm_target(a) == "/" for a in _positionals(args)):
            return "recursively changes permissions on the root directory"
        if name == "git" and "push" in args:
            after = args[args.index("push") + 1:]
            forced = any(a == "--force" or (a.startswith("-") and not a.startswith("--") and "f" in a[1:]) or a.startswith("+")
                         for a in after)
            if forced and any(a.split(":")[-1].lstrip("+") in ("main", "master") for a in after if not a.startswith("-")):
                return "force-pushes main/master"
    return None


def _uses_sudo(cmd: str) -> bool:
    return any("sudo" in seen or "doas" in seen or (w and w[0] in ("sudo", "doas")) for seen, w in _commands(cmd)[0])


def _subseq(want: list[str], have: list[str]) -> bool:
    it = iter(have)
    return all(any(h == x for h in it) for x in want)


def _web_match(spec: str, target: str) -> bool:
    match = re.fullmatch(r"web(?:\((.*)\))?", spec.strip(), re.IGNORECASE)
    if not match:
        return False
    pattern = (match.group(1) or "").strip().casefold()
    if not pattern or pattern == "*":
        return True

    is_search = target.startswith("search:")
    if is_search:
        host = target[len("search:"):].split(maxsplit=1)[0].casefold() if target[len("search:"):].strip() else ""
    else:
        try:
            parsed = urlsplit(target)
            host = (parsed.hostname or "").casefold()
            if parsed.scheme.casefold() not in {"http", "https"} or parsed.username or parsed.password:
                return False
        except ValueError:
            return False
    if not host:
        return False

    try:
        host = host.rstrip(".").encode("idna").decode("ascii")
        wildcard = pattern.startswith("*.")
        domain = pattern[2:] if wildcard else pattern
        domain = domain.rstrip(".").encode("idna").decode("ascii")
    except UnicodeError:
        return False
    if is_search:
        return host == domain and not wildcard
    if wildcard:
        return host.endswith("." + domain) and host != domain
    return host == domain or host.endswith("." + domain)


def _spec_match(spec: str, kind: str, cmd: str, deny: bool = False) -> bool:
    """Allow rules match only if EVERY segment starts with the rule's words and the command has no redirect,
    background `&`, substitution or env prefix. Deny rules match if ANY command anywhere in it is the rule's program
    (by base name, looking through wrappers such as env, xargs, nohup, time, sudo)."""
    m = re.fullmatch(r"(\w+)(?:\((.*)\))?", spec.strip())
    if not m or m.group(1) != kind:
        return False
    if kind == "web":
        return _web_match(spec, cmd)
    pat = (m.group(2) or "").strip()
    if not pat or pat == "*":
        return True
    pat = pat[:-2] if pat.endswith(":*") else pat
    want = pat.split()
    if not want:
        return True
    if deny:
        want0 = os.path.basename(want[0])
        for seen, w in _commands(cmd)[0]:
            if len(want) == 1 and want0 in seen:
                return True
            if w and w[0] == want0 and (w[1:len(want)] == want[1:] or _subseq(want[1:], w[1:])):
                return True
        return False
    if re.search(r"[$`\n\r]", cmd):
        return False
    parsed = _parse(cmd)
    if parsed is None or parsed[1] or not parsed[0]:
        return False
    return all(not _ASSIGN.match(s[0]) and s[:len(want)] == want for s in parsed[0])


def rule_for(kind: str, cmd: str) -> str:
    """The rule remembered for 'always' / 'never' answers; the permission prompt shows exactly this."""
    if kind != "shell":
        if kind == "web":
            if cmd.startswith("search:"):
                provider = cmd[len("search:"):].split(maxsplit=1)[0] if cmd[len("search:"):].strip() else ""
                return f"web({provider})" if provider else "web"
            try:
                parsed = urlsplit(cmd)
                host = parsed.hostname or ""
                if parsed.scheme.casefold() in {"http", "https"} and host and not parsed.username and not parsed.password:
                    return f"web({host.casefold().rstrip('.')})"
            except ValueError:
                pass
        return kind
    parsed = _parse(cmd)
    first = None
    if parsed and parsed[0]:
        w = _strip_env(parsed[0][0])
        first = w[0] if w else None
    return f"shell({first or (cmd.split() or ['?'])[0]})"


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
            if hard_deny(cmd):
                return "deny", "blocked: this command is destructive enough to be refused in every mode"
            if _uses_sudo(cmd) and not any(_spec_match(s, "shell", "sudo") for s in self.allow + self.session_allow):
                return "deny", "sudo is refused unless you explicitly /allow shell(sudo)"
        for spec in self.deny:
            if _spec_match(spec, kind, cmd, deny=True):
                return "deny", f"denied by rule {spec}"
        if kind == "web":
            if any(_web_match(spec, cmd) for spec in self.allow + self.session_allow):
                return "allow", "allowed by rule"
            if self.mode == "auto":
                return "allow", "auto mode"
            if self.mode == "plan":
                return "deny", "plan mode: web access requires an allow rule"
            return "ask", "needs approval"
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
        rule = rule_for(kind, cmd)                   # the same rule the prompt displayed
        if ans == "y":
            return True, "approved once"
        if ans == "a":
            self.session_allow.append(rule)
            return True, f"approved; {rule} allowed for this session"
        if ans == "A":
            self.mode = "auto"
            return True, "auto mode on for the rest of the session"
        if ans == "N":
            self.add(rule, deny=True, persist=False)
            return False, f"refused; {rule} denied for this session"
        return False, "refused by the user"
