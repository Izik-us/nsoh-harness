"""Model provider registry: links, API-key env vars, detection, model discovery and client construction.

Ollama keeps its native API (model pull/load/context probing). Every hosted provider uses either the
universal OpenAI-compatible ``/chat/completions`` API or Anthropic's native ``/messages`` API.
"""
from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from ..core.models import ModelManager


def _p(
    id: str,
    name: str,
    kind: str = "openai",
    url: str = "",
    key_env: str = "",
    key_envs: tuple[str, ...] = (),
    *,
    requires_key: bool = False,
    link: str = "",
    local: bool = False,
    default_model: str = "",
    models: tuple[str, ...] = (),
    hosts: tuple[str, ...] = (),
    hint: str = "",
) -> dict:
    envs = tuple(key_envs) or ((key_env,) if key_env else ())
    return {
        "id": id,
        "name": name,
        "kind": kind,
        "url": url,
        "key_env": envs[0] if envs else "",
        "key_envs": envs,
        "requires_key": requires_key,
        "link": link,
        "local": local,
        "default_model": default_model,
        "models": models,
        "hosts": hosts,
        "hint": hint,
    }


PROVIDERS: tuple[dict, ...] = (
    # --- local / self-hosted -------------------------------------------------
    _p(
        "ollama", "Ollama (local)", "ollama", "http://localhost:11434",
        link="https://ollama.com", local=True, default_model="qwen3.5:9b",
        hosts=("localhost:11434", "127.0.0.1:11434", "ollama:11434"),
        hint="Local models via Ollama (native API, warm-load)",
    ),
    _p(
        "lmstudio", "LM Studio (local)", url="http://localhost:1234/v1",
        link="https://lmstudio.ai", local=True,
        hosts=("localhost:1234", "127.0.0.1:1234"),
        hint="Local OpenAI-compatible server",
    ),
    _p(
        "vllm", "vLLM (local)", url="http://localhost:8000/v1",
        link="https://docs.vllm.ai", local=True,
        hosts=("localhost:8000", "127.0.0.1:8000"),
        hint="vLLM OpenAI-compatible server",
    ),
    _p(
        "llama-cpp", "llama.cpp (local)", url="http://localhost:8080/v1",
        link="https://github.com/ggml-org/llama.cpp", local=True,
        hosts=("localhost:8080", "127.0.0.1:8080"),
        hint="llama-server OpenAI-compatible endpoint",
    ),
    _p(
        "jan", "Jan (local)", url="http://localhost:1337/v1",
        link="https://jan.ai", local=True,
        hosts=("localhost:1337", "127.0.0.1:1337"),
        hint="Jan local API server",
    ),
    _p(
        "textgen", "text-generation-webui (local)", url="http://localhost:5000/v1",
        link="https://github.com/oobabooga/text-generation-webui", local=True,
        hosts=("localhost:5000", "127.0.0.1:5000"),
        hint="Oobabooga OpenAI-compatible API",
    ),
    _p(
        "litellm", "LiteLLM proxy (local)", url="http://localhost:4000/v1",
        key_env="LITELLM_API_KEY", link="https://docs.litellm.ai", local=True,
        hosts=("localhost:4000", "127.0.0.1:4000"),
        hint="LiteLLM gateway (key optional)",
    ),
    _p(
        "custom", "Custom (OpenAI-compatible)", url="",
        hint="Any OpenAI-compatible /chat/completions server (vLLM, llama.cpp, LiteLLM, ...)",
    ),
    # --- frontier hosted providers ------------------------------------------
    _p(
        "openai", "OpenAI", url="https://api.openai.com/v1", key_env="OPENAI_API_KEY",
        requires_key=True, link="https://platform.openai.com/api-keys",
        default_model="gpt-4o-mini",
        models=("gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1", "o4-mini"),
        hosts=("api.openai.com",), hint="GPT models",
    ),
    _p(
        "anthropic", "Anthropic (Claude)", "anthropic", "https://api.anthropic.com/v1",
        key_env="ANTHROPIC_API_KEY", requires_key=True,
        link="https://console.anthropic.com/settings/keys",
        default_model="claude-sonnet-4-5",
        models=("claude-sonnet-4-5", "claude-haiku-4-5", "claude-opus-4-1", "claude-3-5-haiku-latest"),
        hosts=("api.anthropic.com",), hint="Claude models (native Messages API)",
    ),
    _p(
        "gemini", "Google Gemini", url="https://generativelanguage.googleapis.com/v1beta/openai",
        key_env="GEMINI_API_KEY", key_envs=("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        requires_key=True, link="https://aistudio.google.com/app/apikey",
        default_model="gemini-2.5-flash",
        models=("gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash", "gemini-2.0-flash-lite"),
        hosts=("generativelanguage.googleapis.com", "aiplatform.googleapis.com"),
        hint="Gemini via the OpenAI-compatible endpoint",
    ),
    _p(
        "xai", "xAI (Grok)", url="https://api.x.ai/v1", key_env="XAI_API_KEY",
        requires_key=True, link="https://console.x.ai",
        default_model="grok-3-mini",
        models=("grok-3-mini", "grok-3", "grok-2-latest", "grok-code-fast-1"),
        hosts=("api.x.ai",), hint="Grok models",
    ),
    _p(
        "mistral", "Mistral", url="https://api.mistral.ai/v1", key_env="MISTRAL_API_KEY",
        requires_key=True, link="https://console.mistral.ai/api-keys",
        default_model="mistral-large-latest",
        models=("mistral-large-latest", "mistral-small-latest", "codestral-latest", "open-mistral-nemo"),
        hosts=("api.mistral.ai",), hint="Mistral + Codestral models",
    ),
    _p(
        "cohere", "Cohere", url="https://api.cohere.ai/compatibility/v1",
        key_env="COHERE_API_KEY", requires_key=True,
        link="https://dashboard.cohere.com/api-keys",
        default_model="command-a-03-2025",
        models=("command-a-03-2025", "command-r-plus-08-2024", "command-r7b-12-2024"),
        hosts=("api.cohere.ai", "api.cohere.com"), hint="Command models via compatibility API",
    ),
    _p(
        "deepseek", "DeepSeek", url="https://api.deepseek.com/v1", key_env="DEEPSEEK_API_KEY",
        requires_key=True, link="https://platform.deepseek.com/api_keys",
        default_model="deepseek-chat",
        models=("deepseek-chat", "deepseek-reasoner"),
        hosts=("api.deepseek.com",), hint="DeepSeek chat + reasoner",
    ),
    _p(
        "groq", "Groq", url="https://api.groq.com/openai/v1", key_env="GROQ_API_KEY",
        requires_key=True, link="https://console.groq.com/keys",
        default_model="llama-3.3-70b-versatile",
        models=("llama-3.3-70b-versatile", "llama-3.1-8b-instant", "openai/gpt-oss-120b", "qwen/qwen3-32b"),
        hosts=("api.groq.com",), hint="Fast hosted inference",
    ),
    _p(
        "together", "Together AI", url="https://api.together.xyz/v1", key_env="TOGETHER_API_KEY",
        requires_key=True, link="https://api.together.ai/settings/api-keys",
        default_model="",
        models=("meta-llama/Llama-3.3-70B-Instruct-Turbo", "Qwen/Qwen2.5-72B-Instruct-Turbo", "deepseek-ai/DeepSeek-V3"),
        hosts=("api.together.xyz", "api.together.ai"), hint="Open-source models hosted",
    ),
    _p(
        "fireworks", "Fireworks AI", url="https://api.fireworks.ai/inference/v1",
        key_env="FIREWORKS_API_KEY", requires_key=True,
        link="https://fireworks.ai/account/api-keys", default_model="",
        models=("accounts/fireworks/models/llama-v3p3-70b-instruct", "accounts/fireworks/models/deepseek-v3"),
        hosts=("api.fireworks.ai",), hint="Fast hosted open models",
    ),
    _p(
        "perplexity", "Perplexity", url="https://api.perplexity.ai",
        key_env="PERPLEXITY_API_KEY", requires_key=True,
        link="https://www.perplexity.ai/settings/api",
        default_model="sonar",
        models=("sonar", "sonar-pro", "sonar-reasoning"),
        hosts=("api.perplexity.ai",), hint="Sonar search-augmented models",
    ),
    _p(
        "openrouter", "OpenRouter", url="https://openrouter.ai/api/v1",
        key_env="OPENROUTER_API_KEY", requires_key=True,
        link="https://openrouter.ai/keys",
        default_model="openai/gpt-4o-mini",
        models=("openai/gpt-4o-mini", "openai/gpt-4o", "anthropic/claude-3.5-sonnet", "google/gemini-2.5-flash"),
        hosts=("openrouter.ai", "api.openrouter.ai"), hint="Many models behind one API",
    ),
    _p(
        "deepinfra", "DeepInfra", url="https://api.deepinfra.com/v1/openai",
        key_env="DEEPINFRA_API_KEY", requires_key=True,
        link="https://deepinfra.com/dash/api_keys", default_model="",
        models=("meta-llama/Llama-3.3-70B-Instruct", "deepseek-ai/DeepSeek-V3", "Qwen/Qwen2.5-72B-Instruct"),
        hosts=("api.deepinfra.com",), hint="Open models at low cost",
    ),
    _p(
        "cerebras", "Cerebras", url="https://api.cerebras.ai/v1", key_env="CEREBRAS_API_KEY",
        requires_key=True, link="https://cloud.cerebras.ai",
        default_model="llama-3.3-70b",
        models=("llama-3.3-70b", "llama3.1-8b", "qwen-3-32b"),
        hosts=("api.cerebras.ai",), hint="Ultra-fast inference",
    ),
    _p(
        "sambanova", "SambaNova", url="https://api.sambanova.ai/v1",
        key_env="SAMBANOVA_API_KEY", requires_key=True,
        link="https://cloud.sambanova.ai/apis", default_model="",
        models=("Meta-Llama-3.3-70B-Instruct", "DeepSeek-R1", "Meta-Llama-3.1-8B-Instruct"),
        hosts=("api.sambanova.ai",), hint="Hosted open models",
    ),
    _p(
        "nvidia", "NVIDIA NIM", url="https://integrate.api.nvidia.com/v1",
        key_env="NVIDIA_API_KEY", requires_key=True,
        link="https://build.nvidia.com", default_model="",
        models=("meta/llama-3.3-70b-instruct", "deepseek-ai/deepseek-r1", "nvidia/llama-3.1-nemotron-70b-instruct"),
        hosts=("integrate.api.nvidia.com",), hint="NVIDIA hosted NIM catalog",
    ),
    _p(
        "huggingface", "Hugging Face", url="https://router.huggingface.co/v1",
        key_env="HF_TOKEN", key_envs=("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"),
        requires_key=True, link="https://huggingface.co/settings/tokens",
        default_model="",
        models=("meta-llama/Llama-3.3-70B-Instruct", "Qwen/Qwen2.5-72B-Instruct"),
        hosts=("router.huggingface.co", "api-inference.huggingface.co"),
        hint="Inference providers via the HF router",
    ),
    _p(
        "github", "GitHub Models", url="https://models.github.ai/inference",
        key_env="GITHUB_TOKEN", key_envs=("GITHUB_TOKEN", "GH_TOKEN"),
        requires_key=True, link="https://github.com/settings/tokens",
        default_model="openai/gpt-4o-mini",
        models=("openai/gpt-4o-mini", "openai/gpt-4o", "meta/Llama-3.3-70B-Instruct"),
        hosts=("models.github.ai", "models.inference.ai.azure.com"),
        hint="GitHub Models catalog (PAT with models:read)",
    ),
    # --- regional / additional hosted providers -----------------------------
    _p(
        "dashscope", "Alibaba Qwen (DashScope)", url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        key_env="DASHSCOPE_API_KEY", requires_key=True,
        link="https://modelstudio.console.alibabacloud.com",
        default_model="qwen-plus",
        models=("qwen-plus", "qwen-max", "qwen-turbo", "qwen3-coder-plus"),
        hosts=("dashscope-intl.aliyuncs.com", "dashscope.aliyuncs.com"),
        hint="Qwen models (international endpoint by default)",
    ),
    _p(
        "moonshot", "Moonshot (Kimi)", url="https://api.moonshot.ai/v1",
        key_env="MOONSHOT_API_KEY", requires_key=True,
        link="https://platform.moonshot.ai/console/api-keys",
        default_model="moonshot-v1-8k",
        models=("kimi-k2-0711-preview", "moonshot-v1-128k", "moonshot-v1-8k"),
        hosts=("api.moonshot.ai", "api.moonshot.cn"),
        hint="Kimi / Moonshot models",
    ),
    _p(
        "zhipu", "Zhipu AI (GLM)", url="https://open.bigmodel.cn/api/paas/v4",
        key_env="ZHIPU_API_KEY", key_envs=("ZHIPU_API_KEY", "ZHIPUAI_API_KEY"),
        requires_key=True, link="https://open.bigmodel.cn/usercenter/apikeys",
        default_model="glm-4-flash",
        models=("glm-4-flash", "glm-4-plus", "glm-4-air"),
        hosts=("open.bigmodel.cn",), hint="GLM models",
    ),
    _p(
        "minimax", "MiniMax", url="https://api.minimax.chat/v1",
        key_env="MINIMAX_API_KEY", requires_key=True,
        link="https://platform.minimaxi.com/user-center/basic-information/interface-key",
        default_model="",
        models=("MiniMax-M1", "MiniMax-Text-01", "abab6.5s-chat"),
        hosts=("api.minimax.chat", "api.minimaxi.com"),
        hint="MiniMax models",
    ),
    _p(
        "siliconflow", "SiliconFlow", url="https://api.siliconflow.cn/v1",
        key_env="SILICONFLOW_API_KEY", requires_key=True,
        link="https://cloud.siliconflow.cn/account/ak", default_model="",
        models=("deepseek-ai/DeepSeek-V3", "Qwen/Qwen2.5-72B-Instruct", "meta-llama/Llama-3.3-70B-Instruct"),
        hosts=("api.siliconflow.cn", "api.siliconflow.com"),
        hint="Hosted open models (China + global)",
    ),
    _p(
        "novita", "Novita AI", url="https://api.novita.ai/v3/openai",
        key_env="NOVITA_API_KEY", requires_key=True,
        link="https://novita.ai/settings/key-management", default_model="",
        models=("meta-llama/llama-3.3-70b-instruct", "deepseek/deepseek-v3", "qwen/qwen-2.5-72b-instruct"),
        hosts=("api.novita.ai",), hint="Open models hosted",
    ),
    _p(
        "nebius", "Nebius AI Studio", url="https://api.studio.nebius.ai/v1",
        key_env="NEBIUS_API_KEY", requires_key=True,
        link="https://studio.nebius.com", default_model="",
        models=("meta-llama/Llama-3.3-70B-Instruct", "deepseek-ai/DeepSeek-R1", "Qwen/Qwen2.5-72B-Instruct"),
        hosts=("api.studio.nebius.ai",), hint="Hosted open models",
    ),
    _p(
        "hyperbolic", "Hyperbolic", url="https://api.hyperbolic.xyz/v1",
        key_env="HYPERBOLIC_API_KEY", requires_key=True,
        link="https://app.hyperbolic.xyz/settings", default_model="",
        models=("meta-llama/Llama-3.3-70B-Instruct", "deepseek-ai/DeepSeek-V3", "Qwen/Qwen2.5-72B-Instruct"),
        hosts=("api.hyperbolic.xyz",), hint="Hosted open models",
    ),
    _p(
        "featherless", "Featherless AI", url="https://api.featherless.ai/v1",
        key_env="FEATHERLESS_API_KEY", requires_key=True,
        link="https://featherless.ai/account/api-keys", default_model="",
        models=("meta-llama/Meta-Llama-3.1-70B-Instruct", "Qwen/Qwen2.5-72B-Instruct"),
        hosts=("api.featherless.ai",), hint="Large open-model library",
    ),
    _p(
        "upstage", "Upstage (Solar)", url="https://api.upstage.ai/v1/solar",
        key_env="UPSTAGE_API_KEY", requires_key=True,
        link="https://console.upstage.ai/api-keys",
        default_model="solar-pro", models=("solar-pro", "solar-mini"),
        hosts=("api.upstage.ai",), hint="Solar models",
    ),
    _p(
        "stepfun", "StepFun", url="https://api.stepfun.com/v1",
        key_env="STEPFUN_API_KEY", requires_key=True,
        link="https://platform.stepfun.com/interface-key",
        default_model="step-2-16k", models=("step-2-16k", "step-1-8k", "step-1-flash"),
        hosts=("api.stepfun.com",), hint="Step models",
    ),
    _p(
        "qianfan", "Baidu Qianfan (ERNIE)", url="https://qianfan.baidubce.com/v2",
        key_env="QIANFAN_API_KEY", requires_key=True,
        link="https://console.bce.baidu.com/qianfan/ais/console/applicationConsole/application",
        default_model="ernie-4.0-8k",
        models=("ernie-4.0-8k", "ernie-3.5-8k", "ernie-speed-128k"),
        hosts=("qianfan.baidubce.com",), hint="ERNIE models",
    ),
    _p(
        "reka", "Reka AI", url="https://api.reka.ai/v1",
        key_env="REKA_API_KEY", requires_key=True,
        link="https://platform.reka.ai",
        default_model="reka-core", models=("reka-core", "reka-flash", "reka-edge"),
        hosts=("api.reka.ai",), hint="Reka multimodal models",
    ),
)

_BY_ID = {p["id"]: p for p in PROVIDERS}


def normalize_provider_id(provider_id: str | None) -> str:
    key = str(provider_id or "").strip().lower().replace("_", "-").replace(" ", "-")
    aliases = {
        "local": "ollama",
        "openai-compatible": "custom",
        "openai-compatible-url": "custom",
        "google": "gemini",
        "claude": "anthropic",
        "lm-studio": "lmstudio",
        "together-ai": "together",
        "together.ai": "together",
        "x-ai": "xai",
        "grok": "xai",
        "llama.cpp": "llama-cpp",
        "llamacpp": "llama-cpp",
        "llama-server": "llama-cpp",
        "v-llm": "vllm",
        "text-generation-webui": "textgen",
        "oobabooga": "textgen",
        "litellm-proxy": "litellm",
        "fireworks-ai": "fireworks",
        "deep-infra": "deepinfra",
        "samba-nova": "sambanova",
        "hugging-face": "huggingface",
        "hf": "huggingface",
        "github-models": "github",
        "dashscope-intl": "dashscope",
        "alibaba": "dashscope",
        "qwen": "dashscope",
        "kimi": "moonshot",
        "glm": "zhipu",
        "silicon-flow": "siliconflow",
        "nebius-ai": "nebius",
        "featherless-ai": "featherless",
        "step-fun": "stepfun",
        "baidu": "qianfan",
        "ernie": "qianfan",
        "reka-ai": "reka",
        "perplexity-ai": "perplexity",
        "mistral-ai": "mistral",
        "deepseek-ai": "deepseek",
        "anthropic-claude": "anthropic",
        "google-gemini": "gemini",
        "nvidia-nim": "nvidia",
        "upstage-solar": "upstage",
        "novita-ai": "novita",
        "minimax-ai": "minimax",
    }
    return aliases.get(key, key)


def get_provider(provider_id: str | None) -> dict | None:
    return _BY_ID.get(normalize_provider_id(provider_id))


def provider_count() -> int:
    return len(PROVIDERS)


def _env_key_name(p: dict, env: dict | None = None) -> str:
    source = os.environ if env is None else env
    for name in p.get("key_envs") or ((p.get("key_env"),) if p.get("key_env") else ()):
        if name and str(source.get(name, "")).strip():
            return name
    return ""


def env_key(provider_id: str | None, env: dict | None = None) -> str:
    p = get_provider(provider_id)
    if p is None:
        return ""
    source = os.environ if env is None else env
    for name in p.get("key_envs") or ((p.get("key_env"),) if p.get("key_env") else ()):
        value = str(source.get(name, "")).strip() if name else ""
        if value:
            return value
    return ""


def normalize_url(url: str) -> str:
    return str(url or "").strip().rstrip("/")


def _netloc(url: str) -> str:
    u = normalize_url(url)
    if not u:
        return ""
    parsed = urlparse(u if "://" in u else "http://" + u)
    return (parsed.netloc or "").lower().split("@")[-1]


def infer_provider(url: str) -> str:
    """Best-effort provider id from an API link typed directly into /connect."""
    netloc = _netloc(url)
    if not netloc:
        return "ollama"
    hostname = netloc.split(":")[0]
    # Exact host:port matches first (local servers), then hostname suffix matches.
    for p in PROVIDERS:
        for h in p.get("hosts") or ():
            if ":" in h and netloc == h:
                return p["id"]
    for p in PROVIDERS:
        for h in p.get("hosts") or ():
            if ":" not in h and (hostname == h or hostname.endswith("." + h)):
                return p["id"]
    return "custom"


def detect_provider(url: str | None = None, env: dict | None = None) -> dict | None:
    """Detect the provider for an API link (URL host) with env-key status."""
    if not url or not normalize_url(url):
        return None
    pid = infer_provider(url)
    spec = get_provider(pid)
    if spec is None:
        return None
    return {
        "provider": pid,
        "name": spec["name"],
        "source": "url" if pid != "custom" else "url-fallback",
        "url": normalize_url(url),
        "key_set": bool(env_key(pid, env)),
        "local": bool(spec.get("local")),
    }


def detect_env_providers(env: dict | None = None) -> list[str]:
    """Provider ids whose API-key environment variable is set."""
    return [p["id"] for p in PROVIDERS if _env_key_name(p, env)]


def _probe_local(url: str, timeout: float = 0.25) -> bool:
    parsed = urlparse(url if "://" in url else "http://" + url)
    host = parsed.hostname
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def provider_specs(probe_local: bool = False, env: dict | None = None) -> list[dict]:
    """Serializable provider list for the TUI (never includes secret values).

    Adds detection metadata: key_set/key_source (env var), reachable (local probe),
    detected + detected_reason when a key is present or a local server answers.
    """
    source = os.environ if env is None else env
    reachable: dict[str, bool] = {}
    local_specs = [p for p in PROVIDERS if p.get("local") and p.get("url")]
    if probe_local and local_specs:
        with ThreadPoolExecutor(max_workers=min(8, len(local_specs))) as pool:
            results = list(pool.map(lambda p: _probe_local(p["url"]), local_specs))
        reachable = {p["id"]: ok for p, ok in zip(local_specs, results)}
    out = []
    for p in PROVIDERS:
        spec = dict(p)
        key_name = _env_key_name(p, source)
        key_set = bool(key_name)
        reachable_flag = bool(reachable.get(p["id"], False))
        reason = ""
        if key_set:
            reason = "key set: " + key_name
        elif reachable_flag:
            reason = "local server running"
        spec.update({
            "key_set": key_set,
            "key_source": key_name,
            "reachable": reachable_flag if p.get("local") else False,
            "detected": key_set or reachable_flag,
            "detected_reason": reason,
        })
        out.append(spec)
    return out


def _http_error(e: urllib.error.HTTPError) -> str:
    try:
        raw = e.read().decode("utf-8", "replace")
    except Exception:
        raw = ""
    msg = ""
    try:
        body = json.loads(raw)
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("error") or "")
            elif err:
                msg = str(err)
            else:
                msg = str(body.get("message") or body.get("detail") or "")
    except ValueError:
        msg = raw
    msg = " ".join((msg or str(e.reason or "")).split())[:240]
    return f"HTTP {e.code}: {msg}" if msg else f"HTTP {e.code}"


def _headers(kind: str, api_key: str) -> dict:
    headers = {"Accept": "application/json"}
    if kind == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
        if api_key:
            headers["x-api-key"] = api_key
    elif api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _parse_models(data) -> list[dict]:
    items = None
    if isinstance(data, dict):
        items = data.get("data")
        if not isinstance(items, list):
            items = data.get("models")
    elif isinstance(data, list):
        items = data
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if isinstance(item, dict):
            name = str(item.get("id") or item.get("name") or item.get("model") or "")
            if not name:
                continue
            size = item.get("size")
            if not isinstance(size, (int, float)) or isinstance(size, bool):
                size = 0
            out.append({"name": name, "size": int(size)})
        elif isinstance(item, str) and item:
            # Gemini style: "models/gemini-2.5-flash" -> keep readable id
            out.append({"name": item.split("/", 1)[1] if item.startswith("models/") else item, "size": 0})
    return out


def list_models(provider_id: str | None, url: str | None = None, api_key: str = "") -> tuple[list[dict], str]:
    """Return (models, error) as ``[{"name", "size"}]``. Never raises."""
    pid = normalize_provider_id(provider_id)
    p = get_provider(pid)
    if p is None:
        return [], f"unknown provider {provider_id!r}"
    url = normalize_url(url or p["url"])
    if not url:
        return [], "an API link is required"
    if p["kind"] == "ollama":
        models, err = ModelManager(url).list_models()
        if err:
            return [], err
        out = []
        for m in models:
            name = str(m.get("name") or m.get("model") or "")
            if name:
                size = m.get("size")
                out.append({"name": name, "size": int(size) if isinstance(size, (int, float)) and not isinstance(size, bool) else 0})
        return out, ""
    key = (api_key or "").strip() or env_key(pid)
    if p.get("requires_key") and not key:
        envs = p.get("key_envs") or (p.get("key_env"),)
        hint = f"set ${envs[0]} or paste one" if envs and envs[0] else "paste one"
        return [], f"{p['name']} needs an API key ({hint})"
    headers = _headers(p["kind"], key)
    try:
        req = urllib.request.Request(url + "/models", headers=headers)
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        return [], f"{p['name']} rejected the request ({_http_error(e)})"
    except Exception as e:
        return [], f"{p['name']} not reachable at {url} ({e})"
    out = _parse_models(data)
    if not out and not isinstance(data, (dict, list)):
        return [], f"unexpected reply from {url}/models"
    out.sort(key=lambda m: m["name"].lower())
    return out, ""


def _is_auth_error(err: str) -> bool:
    low = (err or "").lower()
    return any(x in low for x in ("needs an api key", "api key", "unauthorized", "forbidden",
                                  "http 401", "http 403", "invalid key", "bad key"))


def known_models(provider_id: str | None) -> list[dict]:
    p = get_provider(provider_id)
    if p is None:
        return []
    out = []
    for name in p.get("models") or ():
        if name:
            out.append({"name": name, "size": 0})
    return out


def detect_models(provider_id: str | None, url: str | None = None, api_key: str = "",
                  include_known: bool = True) -> dict:
    """Detect available models: live provider listing, falling back to known model ids.

    Returns ``{"models", "source": "api"|"known"|"none", "error"}``. Fallback ids are only used
    for hosted providers when the live listing failed for a non-auth reason (network, 404, ...).
    """
    pid = normalize_provider_id(provider_id)
    p = get_provider(pid)
    if p is None:
        return {"models": [], "source": "none", "error": f"unknown provider {provider_id!r}"}
    models, err = list_models(pid, url, api_key)
    if models:
        return {"models": models, "source": "api", "error": ""}
    if include_known and not p.get("local") and not _is_auth_error(err):
        fallback = known_models(pid)
        if fallback:
            return {"models": fallback, "source": "known", "error": err or "live model listing failed"}
    return {"models": [], "source": "none", "error": err}


def build_llm(provider_id: str | None, model: str, url: str | None = None, api_key: str = "",
              num_ctx: int = 8192, embed_model: str = "", telemetry=None):
    """Construct an LLM client for the provider kind (raises ValueError for an unknown provider)."""
    from .client import AnthropicLLM, OllamaLLM, OpenAICompatLLM

    pid = normalize_provider_id(provider_id)
    p = get_provider(pid)
    if p is None:
        raise ValueError(f"unknown provider {provider_id!r}")
    base = normalize_url(url or p["url"])
    if not base:
        raise ValueError("an API link is required")
    if not str(model or "").strip():
        raise ValueError("a model name is required")
    model = str(model).strip()
    if p["kind"] == "ollama":
        return OllamaLLM(model, base, num_ctx, embed_model or "nomic-embed-text", telemetry=telemetry)
    if p["kind"] == "anthropic":
        return AnthropicLLM(model, base, api_key, num_ctx, telemetry=telemetry, provider=pid)
    return OpenAICompatLLM(model, base, api_key, num_ctx, telemetry=telemetry, provider=pid)
