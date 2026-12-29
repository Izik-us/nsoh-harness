"""CHIMERA contract: package imports cleanly and public API names resolve (side-effect-free import)."""
from nsoh.utilities.contracts import fail, require

require("torch")
try:
    import chimera
except Exception as e:
    fail(f"import chimera failed: {type(e).__name__}: {e}")
missing = [n for n in ("CHIMERAv2", "NRPSConstraints", "CodonOptimizer") if not hasattr(chimera, n)]
if missing:
    fail(f"public API missing: {missing}")
print("import smoke ok")
