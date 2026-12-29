from __future__ import annotations

import hashlib
import math
import os
import re
import sys
from dataclasses import dataclass, fields
from pathlib import Path
from urllib.parse import urlparse

from .textio import JSONFileError, read_json, read_json_strict, write_json


def user_config_dir() -> Path:
    """Per-user nsoh configuration: $XDG_CONFIG_HOME/nsoh (default ~/.config/nsoh; %APPDATA%\\nsoh on Windows).
    Things a cloned repository must not be able to grant itself (permission rules, trusted model servers) live here."""
    base = os.environ.get("XDG_CONFIG_HOME") or (
        os.environ.get("APPDATA") if os.name == "nt" else None
    )
    return Path(base) / "nsoh" if base else Path.home() / ".config" / "nsoh"


def is_local_url(url: str) -> bool:
    try:
        host = (urlparse(str(url)).hostname or "").lower()
    except ValueError:
        return False
    return (
        host in ("localhost", "::1", "0.0.0.0")
        or host.startswith("127.")
        or host.endswith(".localhost")
    )


def _ask_tty(repo: Path, url: str) -> bool | None:
    """Ask on the terminal; None when nobody can answer (pipes, RPC, CI)."""
    if not (sys.stdin and sys.stdin.isatty() and sys.stderr and sys.stderr.isatty()):
        return None
    sys.stderr.write(
        f"{repo / '.nsoh' / 'config.json'} sets the model server to {url}, which is not this machine.\n"
        "Your prompts and source code would be sent there. Use it for this repository? [y/N] "
    )
    sys.stderr.flush()
    try:
        return input().strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return None


def _approve_remote_url(repo: Path, url: str, confirm=None) -> bool:
    """A repository's own config may not silently send code to a remote server: confirm once, remember per repo."""
    store = user_config_dir() / "model_urls.json"
    known = read_json(store, {})
    known = known if isinstance(known, dict) else {}
    answer = (known.get(str(repo)) or {}).get(url)
    if isinstance(answer, bool):
        return answer
    answer = (confirm or _ask_tty)(repo, url)
    if answer is None:
        sys.stderr.write(
            f"nsoh: ignoring ollama_url {url} from {repo / '.nsoh' / 'config.json'}: it is not this machine and "
            "nobody confirmed it (run nsoh interactively once in this repository to approve it)\n"
        )
        return False
    known.setdefault(str(repo), {})[url] = bool(answer)
    store.parent.mkdir(parents=True, exist_ok=True)
    write_json(store, known, indent=2)
    return bool(answer)


@dataclass
class HarnessConfig:
    repo: Path
    model: str = "qwen3.5:9b"
    ollama_url: str = "http://localhost:11434"
    embed_model: str = "nomic-embed-text"
    temperature: float = 0.4  # interactive agent/chat sampling temperature
    num_ctx: int = 60000  # window we PLAN against (not the model's max): small windows keep 12B models sharp
    pack_budget: int = 45000  # tokens of verified context per task
    map_budget: int = 12000  # tokens of repo-map skeleton inside the pack
    n_samples: int = 3  # best-of-N proposals per round
    max_repairs: int = 3
    max_subtasks: int = 5
    max_steps: int = (
        40  # model turns per message (you are asked before it stops at the limit)
    )
    extend_steps: int = 20  # extra turns granted each time you answer 'keep going'
    max_also: int = 3  # extra read-only calls the model may batch into one turn
    loop_limit: int = 5  # consecutive no-progress repeats tolerated before stopping
    invalid_limit: int = 6  # consecutive invalid replies tolerated before stopping
    shell_timeout: int = 1800
    temps: tuple = (0.2, 0.5, 0.8)
    use_embeddings: bool = False
    test_timeout: int = 1800
    contract_timeout: int = 300
    max_changed_lines: int = 600
    gen_reserve: int = (
        3000  # tokens kept free for the model's reply when fitting prompts
    )
    require_read_before_edit: bool = (
        True  # APCM gate: refuse edits to files whose code the model never saw
    )
    strict_schema: bool = True  # decode tool calls under a per-tool argument schema (auto-falls back if the server rejects it)
    use_skills: bool = True  # proven-recipe library learned from verified turns
    state_dirname: str = ".nsoh"
    web_timeout: float = 20.0
    web_max_bytes: int = 3 * 1024 * 1024
    web_cache_ttl: int = 24 * 60 * 60
    web_max_fetches_per_turn: int = 12
    web_respect_robots: bool = True
    web_searx_url: str = ""

    @property
    def reply_tokens(self) -> int:
        return reply_limit(self)

    @property
    def pack_tokens(self) -> int:
        return pack_limit(self)

    @property
    def map_tokens(self) -> int:
        return map_limit(self)

    @property
    def state_dir(self) -> Path:
        d = Path(self.repo) / self.state_dirname
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def permissions_path(self) -> Path:
        """Persistent allow/deny rules for this repository, kept in user-level config keyed by the resolved repo path
        (a repository's own .nsoh/permissions.json is never read: a clone could pre-approve every command)."""
        repo = Path(self.repo).resolve()
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", repo.name) or "repo"
        return (
            user_config_dir()
            / "permissions"
            / f"{name}-{hashlib.sha256(str(repo).encode()).hexdigest()[:16]}.json"
        )

    @property
    def web_access_path(self) -> Path:
        """Per-repository web switch and rules in user config, never in the cloned repository."""
        repo = Path(self.repo).resolve()
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", repo.name) or "repo"
        key = f"{name}-{hashlib.sha256(str(repo).encode()).hexdigest()[:16]}.json"
        return user_config_dir() / "web_access" / key

    @classmethod
    def load(cls, repo, confirm_url=None, **overrides) -> "HarnessConfig":
        """confirm_url(repo, url) -> bool | None is asked before a repo-supplied remote model URL is first used."""
        repo = Path(repo).resolve()
        kw: dict = {}
        f = repo / ".nsoh" / "config.json"
        names = {x.name for x in fields(cls)}
        if f.exists():
            d = read_json_strict(
                f
            )  # a file that exists but does not parse stops the command
            if not isinstance(d, dict):
                raise JSONFileError(
                    f"{f}: expected a JSON object at the top level, got {type(d).__name__}"
                )
            types = {x.name: type(x.default) for x in fields(cls) if x.name != "repo"}
            for k, v in d.items():
                want = types.get(k)
                if want is None:
                    continue
                if want is tuple:
                    good = (
                        isinstance(v, (list, tuple))
                        and bool(v)
                        and all(
                            isinstance(t, (int, float)) and not isinstance(t, bool)
                            for t in v
                        )
                    )
                elif want is float:
                    good = isinstance(v, (int, float)) and not isinstance(v, bool)
                elif want is int:
                    good = isinstance(v, int) and not isinstance(v, bool)
                else:
                    good = isinstance(v, want)
                if not good:
                    raise JSONFileError(
                        f"{f}: setting {k!r} must be {want.__name__ if want is not tuple else 'a non-empty list of numbers'}, "
                        f"got {type(v).__name__} {str(v)[:60]!r}"
                    )
            if "web_timeout" in d and (
                not math.isfinite(d["web_timeout"]) or d["web_timeout"] <= 0
            ):
                raise JSONFileError(
                    f"{f}: setting 'web_timeout' must be a positive finite number"
                )
            for name in (
                "web_max_bytes",
                "web_cache_ttl",
                "web_max_fetches_per_turn",
            ):
                if name in d and d[name] <= 0:
                    raise JSONFileError(
                        f"{f}: setting {name!r} must be a positive integer"
                    )
            kw.update(d)
            url = kw.get("ollama_url")
            if (
                url
                and overrides.get("ollama_url") is None
                and not is_local_url(str(url))
                and not _approve_remote_url(repo, str(url), confirm_url)
            ):
                kw.pop("ollama_url")
            if not re.fullmatch(
                r"\.?[A-Za-z0-9_-][A-Za-z0-9_.-]*",
                str(kw.get("state_dirname", ".nsoh")),
            ):
                kw.pop(
                    "state_dirname"
                )  # the state directory must stay inside the repository
        kw.update({k: v for k, v in overrides.items() if v is not None})
        kw = {
            k: (tuple(v) if k == "temps" else v)
            for k, v in kw.items()
            if k in names and k != "repo"
        }
        return cls(repo=repo, **kw)


PACK_OVERHEAD = 1200  # tokens of pipeline instructions, task text and output contract around a context pack


def _int(value, default: int) -> int:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else default
    )


def reply_limit(cfg, window: int | None = None) -> int:
    """Tokens reserved for (and allowed in) the model's reply: the generation reserve, at most a quarter of the window."""
    window = _int(window, _int(getattr(cfg, "num_ctx", 8192), 8192))
    return max(
        128, min(_int(getattr(cfg, "gen_reserve", 3000), 3000), max(256, window // 4))
    )


def pack_limit(cfg, window: int | None = None) -> int:
    """Context-pack budget: the configured value, never more than the window minus the reply and fixed overhead."""
    window = _int(window, _int(getattr(cfg, "num_ctx", 8192), 8192))
    room = window - reply_limit(cfg, window) - PACK_OVERHEAD
    return max(256, min(_int(getattr(cfg, "pack_budget", 45000), 45000), room))


def map_limit(cfg, window: int | None = None) -> int:
    """Repo-map budget, scaled down with the pack budget."""
    configured_pack = _int(getattr(cfg, "pack_budget", 45000), 45000)
    configured_map = _int(getattr(cfg, "map_budget", 12000), 12000)
    return max(
        64,
        min(
            configured_map, configured_map * pack_limit(cfg, window) // configured_pack
        ),
    )
