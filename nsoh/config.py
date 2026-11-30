from __future__ import annotations

from dataclasses import dataclass, fields
from pathlib import Path

from .textio import read_json


@dataclass
class HarnessConfig:
    repo: Path
    model: str = "gemma4:12b"
    ollama_url: str = "http://localhost:11434"
    embed_model: str = "nomic-embed-text"
    num_ctx: int = 60000            # window we PLAN against (not the model's max): small windows keep 12B models sharp
    pack_budget: int = 45000        # tokens of verified context per task
    map_budget: int = 12000         # tokens of repo-map skeleton inside the pack
    n_samples: int = 3             # best-of-N proposals per round
    max_repairs: int = 3
    max_subtasks: int = 5
    max_steps: int = 40            # model turns per message (you are asked before it stops at the limit)
    extend_steps: int = 20         # extra turns granted each time you answer 'keep going'
    max_also: int = 3              # extra read-only calls the model may batch into one turn
    loop_limit: int = 5            # consecutive no-progress repeats tolerated before stopping
    invalid_limit: int = 6         # consecutive invalid replies tolerated before stopping
    shell_timeout: int = 120
    temps: tuple = (0.2, 0.5, 0.8)
    use_embeddings: bool = False
    test_timeout: int = 600
    contract_timeout: int = 300
    max_changed_lines: int = 600
    gen_reserve: int = 3000        # tokens kept free for the model's reply when fitting prompts
    require_read_before_edit: bool = True   # APCM gate: refuse edits to files whose code the model never saw
    strict_schema: bool = True     # decode tool calls under a per-tool argument schema (auto-falls back if the server rejects it)
    use_skills: bool = True        # proven-recipe library learned from verified turns
    state_dirname: str = ".nsoh"

    @property
    def state_dir(self) -> Path:
        d = Path(self.repo) / self.state_dirname
        d.mkdir(parents=True, exist_ok=True)
        return d

    @classmethod
    def load(cls, repo, **overrides) -> "HarnessConfig":
        repo = Path(repo).resolve()
        kw: dict = {}
        f = repo / ".nsoh" / "config.json"
        if f.exists():
            kw.update(read_json(f, {}) or {})
        kw.update({k: v for k, v in overrides.items() if v is not None})
        names = {x.name for x in fields(cls)}
        kw = {k: (tuple(v) if k == "temps" else v) for k, v in kw.items() if k in names and k != "repo"}
        return cls(repo=repo, **kw)
