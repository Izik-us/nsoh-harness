"""Model loading system (Ollama): list, pull with progress, warm-load with keep_alive, unload, inspect, readiness check."""
from __future__ import annotations

import json
import time
import urllib.request


class ModelManager:
    def __init__(self, url: str = "http://localhost:11434"):
        self.url = url.rstrip("/")
        self.last_error = ""

    def _post(self, path: str, payload: dict, timeout: float = 60, stream: bool = False):
        req = urllib.request.Request(self.url + path, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        r = urllib.request.urlopen(req, timeout=timeout)
        if stream:
            return (json.loads(l) for l in r if l.strip())
        return json.loads(r.read())

    def tags(self) -> list[dict]:
        return self.list_models()[0]

    def list_models(self) -> tuple[list[dict], str]:
        """-> (models, error). An unreachable server is an error; a reachable server with no models is not."""
        try:
            with urllib.request.urlopen(self.url + "/api/tags", timeout=5) as r:
                d = json.loads(r.read())
        except Exception as e:
            self.last_error = f"Ollama not reachable at {self.url} ({e}). Start it with `ollama serve`."
            return [], self.last_error
        models = d.get("models") if isinstance(d, dict) else None
        if not isinstance(models, list):
            self.last_error = f"unexpected reply from {self.url}/api/tags"
            return [], self.last_error
        return [m for m in models if isinstance(m, dict)], ""

    def reachable(self) -> bool:
        try:
            urllib.request.urlopen(self.url + "/api/tags", timeout=3).read()
            return True
        except Exception:
            return False

    def has(self, name: str) -> bool:
        names = {m.get("name", "") for m in self.tags()}
        return name in names or (":" not in name and f"{name}:latest" in names)

    def show(self, name: str) -> dict:
        try:
            d = self._post("/api/show", {"model": name}, 20)
        except Exception as e:
            return {"error": str(e)[:100]}
        if not isinstance(d, dict) or d.get("error"):
            return {"error": str(d.get("error") if isinstance(d, dict) else "unexpected reply")[:200]}
        info = d.get("model_info", {}) or {}
        ctx = next((v for k, v in info.items() if k.endswith(".context_length")), None)
        det = d.get("details", {}) or {}
        return {"family": det.get("family"), "params": det.get("parameter_size"), "quant": det.get("quantization_level"),
                "max_ctx": ctx, "capabilities": d.get("capabilities", [])}

    def pull(self, name: str, on_progress=None) -> bool:
        self.last_error = ""
        try:
            ok = False
            for ev in self._post("/api/pull", {"model": name, "stream": True}, 3600, stream=True):
                if not isinstance(ev, dict):
                    continue
                if ev.get("error"):
                    self.last_error = str(ev["error"])
                    ev = {**ev, "status": f"error: {ev['error']}"}
                if on_progress:
                    on_progress(ev)
                ok = ok or ev.get("status") == "success"
            if not ok and not self.last_error:
                self.last_error = "the pull stream ended without success"
            return ok and not self.last_error
        except Exception as e:
            self.last_error = str(e)
            if on_progress:
                on_progress({"status": f"error: {e}"})
            return False

    def load(self, name: str, num_ctx: int = 8192, keep_alive: str = "60m") -> dict:
        """Warm the model into memory with the exact context size we will use (avoids a reload on the first real call)."""
        t = time.time()
        try:
            d = self._post("/api/generate", {"model": name, "prompt": "", "keep_alive": keep_alive, "stream": False,
                                             "options": {"num_ctx": num_ctx}}, 600)
            if isinstance(d, dict) and d.get("error"):
                return {"ok": False, "error": str(d["error"])[:200], "load_s": time.time() - t}
            return {"ok": True, "load_s": time.time() - t}
        except Exception as e:
            return {"ok": False, "error": str(e)[:120], "load_s": time.time() - t}

    def unload(self, name: str) -> bool:
        try:
            d = self._post("/api/generate", {"model": name, "prompt": "", "keep_alive": 0, "stream": False}, 30)
        except Exception as e:
            self.last_error = str(e)
            return False
        if isinstance(d, dict) and d.get("error"):
            self.last_error = str(d["error"])
            return False
        return True

    def ensure(self, name: str, num_ctx: int = 8192, auto_pull: bool = False, on_progress=None, keep_alive: str = "60m") -> dict:
        """Readiness pipeline: server reachable -> model present (optionally pull) -> inspect -> warm load."""
        out: dict = {"model": name, "ready": False, "warnings": []}
        if not self.reachable():
            out["error"] = f"Ollama not reachable at {self.url}. Start it with `ollama serve`."
            return out
        if not self.has(name):
            if not auto_pull or not self.pull(name, on_progress):
                out["error"] = f"model {name!r} is not installed. Run: ollama pull {name}  (or `nsoh models pull {name}`)"
                return out
        out.update(self.show(name))
        max_ctx = out.get("max_ctx")
        if isinstance(max_ctx, int) and not isinstance(max_ctx, bool) and 0 < max_ctx < num_ctx:
            # Plan and load against what the model can actually hold, not the larger configured value.
            out["warnings"].append(f"num_ctx {num_ctx} exceeds the model's max context {max_ctx}; using {max_ctx}")
            num_ctx = max_ctx
        out["num_ctx"] = num_ctx
        if num_ctx > 16384:
            out["warnings"].append("large num_ctx raises VRAM use and slows prefill; small verified packs usually work better")
        ld = self.load(name, num_ctx, keep_alive)
        out["ready"], out["load_s"] = ld["ok"], ld["load_s"]
        if not ld["ok"]:
            out["error"] = ld.get("error", "load failed")
        return out
