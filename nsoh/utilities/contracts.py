"""Helpers for project contract scripts (run inside the sandbox). Exit code 77 = skipped."""
from __future__ import annotations

import importlib
import sys
from typing import Any, cast

SKIP = 77


def skip(msg: str):
    print(f"SKIP: {msg}")
    sys.exit(SKIP)


def require(module: str):
    try:
        return __import__(module)
    except Exception as e:
        skip(f"{module} unavailable ({type(e).__name__})")


def fail(msg: str):
    print(f"CONTRACT VIOLATION: {msg}")
    sys.exit(1)


def param_accounting(model) -> dict:
    total = sum(p.numel() for p in model.parameters())
    trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
    return {"total": total, "trainable": trainable, "frozen": total - trainable}


def group_accounting(model, prefixes: list[str]) -> dict[str, dict]:
    out = {}
    for pre in prefixes:
        ps = [p for n, p in model.named_parameters() if n.startswith(pre)]
        out[pre] = {"params": sum(p.numel() for p in ps), "trainable": sum(p.numel() for p in ps if p.requires_grad)}
    return out


def assert_finite_params(model):
    torch = cast(Any, importlib.import_module("torch"))
    bad = [n for n, p in model.named_parameters() if not torch.isfinite(p).all()]
    if bad:
        fail(f"non-finite parameters: {bad[:5]}")


def meta_forward(build, *shape_args):
    """Best-effort shape dry-run on the meta device (no memory, no GPU): returns the output or fails the contract."""
    torch = cast(Any, importlib.import_module("torch"))
    try:
        with torch.device("meta"):
            model = build()
            return model(*[torch.empty(*s, device="meta") for s in shape_args])
    except Exception as e:
        fail(f"meta-device forward failed: {type(e).__name__}: {e}")
