"""Command approval policy (modelled on GitHub Copilot CLI): modes, allow/deny patterns, read-only auto-approval.

  mode ask   (default) read-only sandbox commands run; repo commands and anything else ask you
  mode auto  every command runs without asking (still subject to deny rules and the hard-deny list)
  mode plan  strictly read-only: nothing that changes state can run

Patterns: `shell` (all commands) · `shell(git)` / `shell(git push)` (command prefix) · `shell(git:*)` · `write`.
Catastrophic commands (rm -rf /, mkfs, fork bombs ...) are refused in every mode."""
from __future__ import annotations

import os
import posixpath
import re
import shlex
from pathlib import Path, PurePosixPath, PureWindowsPath

from .textio import read_json, write_json

HARD_DENY_COMMANDS = {"shutdown", "reboot", "halt", "poweroff", "mkfs"}

SAFE = {"ls", "dir", "cat", "head", "tail", "wc", "pwd", "echo", "which", "whoami", "date", "uname", "grep", "egrep",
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


class _ShellToken(str):
    """String token retaining whether punctuation originated inside quotes/escapes."""

    def __new__(cls, value: str, literal: bool = False):
        instance = super().__new__(cls, value)
        instance.literal = literal
        return instance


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
            current.append(_ShellToken(token, literal))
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


def _references_external_path(argument: str) -> bool:
    """Return whether an argument explicitly addresses outside the workspace."""
    value = str(argument)
    if value.startswith("~"):
        return True
    normalized = value.replace("\\", "/")
    if Path(normalized).is_absolute() or PureWindowsPath(value).is_absolute():
        return True
    if ".." in PurePosixPath(normalized).parts or ".." in PureWindowsPath(value).parts:
        return True
    # Options such as --file=/outside/path still carry an external path argument.
    if "=" in normalized:
        option_value = normalized.split("=", 1)[1]
        if option_value.startswith("~") or Path(option_value).is_absolute() or PureWindowsPath(option_value).is_absolute():
            return True
        if ".." in PurePosixPath(option_value).parts or ".." in PureWindowsPath(option_value).parts:
            return True
    return False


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
        if any(_references_external_path(argument) for argument in args):
            return False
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

def _normalized_delete_target(target: str) -> str:
    """Normalize a delete target independent of the host path flavour.

    The shell classifier runs on Windows too, but the model can still request
    POSIX paths such as / or /home/user. Preserve those semantics rather than
    letting ntpath reinterpret them relative to the current drive.
    """
    value = str(target).strip().replace("\\", "/")
    home = str(os.environ.get("HOME") or Path.home()).replace("\\", "/").rstrip("/")
    if value == "~" or value.startswith("~/"):
        value = home + value[1:]
    value = value.replace("$" + "{HOME}", home).replace("$HOME", home)
    if value.endswith("/*"):
        value = value[:-2] or "/"
    value = value.rstrip("/") or "/"
    return posixpath.normpath(value)


def _rm_targets_root_or_home(tokens: list[str]) -> bool:
    args = tokens[1:]
    recursive = False
    targets: list[str] = []
    options = True
    for arg in args:
        if options and arg == "--":
            options = False
            continue
        if options and arg.startswith("-") and arg != "-":
            if arg == "--recursive":
                recursive = True
            elif not arg.startswith("--") and ("r" in arg[1:] or "R" in arg[1:]):
                recursive = True
            continue
        options = False
        targets.append(arg)
    if not recursive:
        return False
    root = _normalized_delete_target("/")
    home = _normalized_delete_target(os.environ.get("HOME") or str(Path.home()))
    return any(_normalized_delete_target(target) in {root, home} for target in targets)


def _hard_deny_segment(tokens: list[str]) -> bool:
    if not tokens:
        return False
    executable = _command_name(tokens[0])
    args = tokens[1:]
    if executable in HARD_DENY_COMMANDS or executable.startswith("mkfs."):
        return True
    if executable == "rm" and _rm_targets_root_or_home(tokens):
        return True
    if executable == "dd" and any(arg.startswith("of=/dev/") for arg in args):
        return True
    if executable == "chmod":
        recursive = any(arg in {"-R", "--recursive"} or (arg.startswith("-") and "R" in arg[1:])
                        for arg in args)
        if recursive and any(arg.lstrip("0") == "777" for arg in args):
            targets = [arg for arg in args if not arg.startswith("-") and arg.lstrip("0") != "777"]
            if any(_normalized_delete_target(target) == _normalized_delete_target("/")
                   for target in targets):
                return True
    if executable == "git" and len(args) >= 2 and args[0] == "push":
        forced = "--force" in args or "-f" in args
        safe_force = any(arg.startswith("--force-with-lease") for arg in args)
        if forced and not safe_force and any(arg in {"main", "master"} for arg in args[1:]):
            return True
    for index, arg in enumerate(tokens[:-1]):
        if arg == ">" and re.fullmatch(r"/dev/(?:sd|nvme|hd)[\w-]+", tokens[index + 1]):
            return True
    # Keep the classic fork-bomb spelling on the hard-deny path even though
    # it is shell syntax rather than a conventional executable invocation.
    if any(token in {":(){", "(){", ":()"} for token in tokens):
        return True
    return False


def _prefix_match(actual: list[str], wanted: list[str], normalize_command: bool = False) -> bool:
    if len(actual) < len(wanted) or not wanted:
        return False
    left, right = list(actual), list(wanted)
    if normalize_command:
        left[0] = _command_name(left[0])
        right[0] = _command_name(right[0])
    return left[:len(right)] == right


def _deny_command_segments(command_segments: list[list[str]]) -> list[list[str]]:
    """Expose commands nested after backgrounding and inside subshell/process-substitution syntax."""
    out: list[list[str]] = []
    for segment in command_segments:
        current: list[str] = []
        for token in segment:
            if not getattr(token, "literal", False) and token in {"&", "(", ")"}:
                if current:
                    out.append(current)
                current = []
            else:
                current.append(token)
        if current:
            out.append(current)
    return out


def _unwrap_command(tokens: list[str]) -> list[str]:
    """Peel common shell utility wrappers to identify the executable they launch."""
    current = list(tokens)
    while current:
        head = _command_name(current[0])
        if head == "env":
            i = 1
            while i < len(current):
                item = current[i]
                if item == "--":
                    i += 1
                    break
                if item in {"-i", "--ignore-environment", "-0", "--null", "-v", "--debug"}:
                    i += 1
                elif item in {"-u", "--unset", "-C", "--chdir"}:
                    i += 2
                elif item.startswith(("--unset=", "--chdir=")) or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", item):
                    i += 1
                else:
                    break
            current = current[i:]
            continue
        if head == "command":
            i = 1
            while i < len(current) and current[i] in {"-p", "-v", "-V"}:
                i += 1
            if i < len(current) and current[i] == "--":
                i += 1
            current = current[i:]
            continue
        if head == "nohup":
            current = current[1:]
            continue
        if head == "time":
            i = 1
            while i < len(current):
                item = current[i]
                if item in {"-p", "--portability"}:
                    i += 1
                elif item in {"-o", "--output", "-f", "--format"}:
                    i += 2
                elif item.startswith(("-o", "-f")) and item not in {"-o", "-f"}:
                    i += 1
                else:
                    break
            current = current[i:]
            continue
        if head == "xargs":
            i = 1
            takes_value = {"-E", "-I", "-L", "-n", "-P", "-s", "-d", "-a",
                           "--eof", "--replace", "--max-lines", "--max-args",
                           "--max-procs", "--max-chars", "--delimiter", "--arg-file"}
            while i < len(current):
                item = current[i]
                if item == "--":
                    i += 1
                    break
                if item in takes_value:
                    i += 2
                elif any(item.startswith(option) and item != option
                         for option in {"-E", "-I", "-L", "-n", "-P", "-s", "-d", "-a"}):
                    i += 1
                elif item.startswith("--") and "=" in item:
                    i += 1
                elif item.startswith("-") and item != "-":
                    i += 1
                else:
                    break
            current = current[i:]
            continue
        break
    return current


def _format_command(parsed: tuple[list[list[str]], list[str], bool]) -> str:
    command_segments, operators, _unsafe = parsed
    pieces = []
    for index, segment in enumerate(command_segments):
        pieces.append(shlex.join(segment))
        if index < len(operators):
            pieces.append(operators[index])
    return " ".join(pieces)


def _spec_match(spec: str, kind: str, cmd: str) -> bool:
    match = re.fullmatch(r"(\w+)(?:\((.*)\))?", spec.strip())
    if not match or match.group(1) != kind:
        return False
    pattern = (match.group(2) or "").strip()
    if kind != "shell":
        if not pattern or pattern == "*":
            return True
        wanted = (pattern[:-2] if pattern.endswith(":*") else pattern).split()
        command_parts = segments(cmd) or [cmd]
        return all(_tokens(part)[:len(wanted)] == wanted for part in command_parts)

    parsed = _parse_command(cmd)
    if parsed is None or parsed[2]:
        return False
    command_segments, command_operators, _ = parsed
    if not pattern or pattern == "*":
        return True

    pattern = pattern[:-2] if pattern.endswith(":*") else pattern
    wanted_parsed = _parse_command(pattern)
    if wanted_parsed is None or wanted_parsed[2]:
        return False
    wanted_segments, wanted_operators, _ = wanted_parsed
    if len(wanted_segments) == 1:
        return all(_prefix_match(segment, wanted_segments[0]) for segment in command_segments)
    if command_operators != wanted_operators or len(command_segments) != len(wanted_segments):
        return False
    return all(_prefix_match(segment, wanted) for segment, wanted in zip(command_segments, wanted_segments))


def _deny_spec_match(spec: str, kind: str, cmd: str) -> bool:
    match = re.fullmatch(r"(\w+)(?:\((.*)\))?", spec.strip())
    if not match or match.group(1) != kind:
        return False
    pattern = (match.group(2) or "").strip()
    if not pattern or pattern == "*":
        return True

    pattern = pattern[:-2] if pattern.endswith(":*") else pattern
    parsed = _parse_command(cmd)
    wanted_parsed = _parse_command(pattern)
    if parsed is None or wanted_parsed is None or wanted_parsed[2]:
        return False
    wanted_segments = [_unwrap_command(segment) for segment in wanted_parsed[0]]
    candidates = [_unwrap_command(segment) for segment in _deny_command_segments(parsed[0])]
    return any(
        _prefix_match(candidate, wanted, normalize_command=True)
        for candidate in candidates
        for wanted in wanted_segments
    )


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
            try:
                if os.name != "nt":
                    os.chmod(self.path, 0o600)
            except OSError:
                pass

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
            parsed = _parse_command(cmd)
            if parsed is not None:
                command_segments = _deny_command_segments(parsed[0])
                for segment in command_segments:
                    effective = _unwrap_command(segment)
                    if _hard_deny_segment(effective):
                        return "deny", "blocked: this command is destructive enough to be refused in every mode"
                    if effective and _command_name(effective[0]) == "sudo":
                        if not any(_spec_match(rule, "shell", "sudo") for rule in self.allow + self.session_allow):
                            return "deny", "sudo is refused unless you explicitly /allow shell(sudo)"
        for spec in self.deny:
            if _deny_spec_match(spec, kind, cmd):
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
        parsed = _parse_command(cmd) if kind == "shell" else None
        display_cmd = _format_command(parsed) if parsed is not None and not parsed[2] else cmd
        ans = self.ask(kind, display_cmd, where)       # y | a | A | n | N
        if ans == "y":
            return True, "approved once"
        if ans == "a":
            if kind != "shell":
                self.session_allow.append(kind)
                return True, f"approved; {kind} allowed for this session"
            if parsed is not None and not parsed[2]:
                rule = f"shell({display_cmd})"
                self.session_allow.append(rule)
                return True, f"approved; {rule} allowed for this session"
            return True, "approved once; unsafe shell syntax was not saved as a session-wide allow rule"
        if ans == "A":
            self.mode = "auto"
            return True, "auto mode on for the rest of the session"
        if ans == "N":
            if kind != "shell":
                self.add(kind, deny=True, persist=False)
                return False, f"refused; {kind} denied for this session"
            if parsed is not None and not parsed[2]:
                rule = f"shell({display_cmd})"
                self.add(rule, deny=True, persist=False)
                return False, f"refused; {rule} denied for this session"
            return False, "refused once; unsafe shell syntax was not saved as a rule"
        return False, "refused by the user"
