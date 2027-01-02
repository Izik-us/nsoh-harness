"""CHIMERA contract: tiny canonical model builds; freeze_pretrained()/count_frozen() agree with the parameter table."""
import importlib
from typing import Any, cast

from nsoh.utilities.contracts import (
    assert_finite_params,
    fail,
    param_accounting,
    require,
)

torch = require("torch")
try:
    CHIMERAv2 = getattr(cast(Any, importlib.import_module("chimera")), "CHIMERAv2")
except Exception as e:  # import failure is itself a violation
    fail(f"`from chimera import CHIMERAv2` failed: {type(e).__name__}: {e}")

model = CHIMERAv2(d_evo_single=32, d_evo_pair=16, d_se3=32, d_pair_out=16, d_mpnn=16,
                  n_flow_blocks=1, n_domains=2, n_modules=2, n_mc_dropout=2)
for method in ("freeze_pretrained", "count_frozen"):
    if not callable(getattr(model, method, None)):        # a deleted method must fail the contract, not skip it
        fail(f"CHIMERAv2.{method}() is missing")
model.freeze_pretrained()
acc = param_accounting(model)
if acc["trainable"] <= 0:
    fail(f"no trainable parameters after freeze_pretrained(): {acc}")
if int(model.count_frozen()) != acc["frozen"]:
    fail(f"count_frozen()={model.count_frozen()} disagrees with requires_grad accounting {acc}")
assert_finite_params(model)
print("param accounting ok", acc)
