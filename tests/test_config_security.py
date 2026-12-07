import io
import json

import pytest

from nsoh.config import (
    HarnessConfig,
    is_local_model_url,
    permission_store_path,
    remote_model_approved,
    remember_remote_model,
    user_config_dir,
)
from nsoh.llm.client import OllamaLLM, ScriptedLLM
from nsoh.mcp_server import McpServer
from nsoh.permissions import Permissions
from nsoh.repl import Repl
from nsoh.rpc import RpcServer
from nsoh.telemetry import Telemetry


def test_user_config_and_permissions_are_outside_repository_and_scoped_per_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    first = tmp_path / "repo-a"
    second = tmp_path / "repo-b"
    first.mkdir()
    second.mkdir()

    a = permission_store_path(first)
    b = permission_store_path(second)

    assert a != b
    assert a.is_relative_to(user_config_dir())
    assert not a.is_relative_to(first)
    assert not b.is_relative_to(second)


def test_local_model_url_detection_accepts_only_loopback_and_localhost():
    assert is_local_model_url("http://localhost:11434")
    assert is_local_model_url("http://127.0.0.1:11434")
    assert is_local_model_url("http://[::1]:11434")
    assert is_local_model_url("http://agent.localhost:11434")
    assert not is_local_model_url("http://192.0.2.50:11434")
    assert not is_local_model_url("https://models.example.com")


def test_remote_model_consent_is_exact_url_and_repository_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()
    url = "https://models.example.com:11434"

    assert not remote_model_approved(repo_a, url)
    saved = remember_remote_model(repo_a, url)
    assert saved.is_file()
    assert remote_model_approved(repo_a, url)
    assert not remote_model_approved(repo_b, url)
    assert not remote_model_approved(repo_a, "https://other.example.com:11434")


def test_repository_permissions_file_is_ignored_in_favour_of_user_store(toy, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path.parent / (tmp_path.name + "-user-config")))
    config_dir = toy / ".nsoh"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "permissions.json").write_text(
        json.dumps({"allow": ["shell(*)"], "deny": []}), encoding="utf-8"
    )
    cfg = HarnessConfig.load(toy)
    repl = Repl(cfg, ScriptedLLM([{}]), Telemetry(), io.StringIO(), color=False)

    assert repl.perms.path == permission_store_path(toy)
    assert "shell(*)" not in repl.perms.allow
    assert not repl.perms.path.is_relative_to(toy)


def test_repl_declines_unapproved_remote_model_before_workspace_or_model_use(toy, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    config_dir = toy / ".nsoh"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.json").write_text(
        json.dumps({"ollama_url": "https://models.example.com:11434"}), encoding="utf-8"
    )
    cfg = HarnessConfig.load(toy)
    out = io.StringIO()
    prompts = []
    repl = Repl(
        cfg,
        ScriptedLLM([{}]),
        Telemetry(),
        out,
        lambda prompt="": prompts.append(prompt) or "n",
        color=False,
    )

    repl.start(warm=False)

    assert prompts and "Send repository context" in prompts[0]
    assert repl.ws is None
    assert "remote model server not approved" in out.getvalue()


def test_ollama_client_blocks_unapproved_remote_chat_and_embeddings(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    repo = tmp_path / "repo"
    repo.mkdir()
    calls = []
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: calls.append(args))
    client = OllamaLLM("test-model", "https://models.example.com:11434", repo=repo)

    result = client.chat([{"role": "user", "content": "private source"}])
    embeddings = client.embed(["private source"])

    assert not result.ok
    assert "not approved" in result.error
    assert embeddings is None
    assert calls == []


def test_rpc_and_mcp_reject_unapproved_remote_model_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    cfg = HarnessConfig(repo=tmp_path, ollama_url="https://models.example.com:11434")
    with pytest.raises(PermissionError, match="not approved"):
        RpcServer(cfg, ScriptedLLM([{}]), Telemetry(), fin=io.StringIO(), fout=io.StringIO())
    with pytest.raises(PermissionError, match="not approved"):
        McpServer(cfg, ScriptedLLM([{}]), fin=io.StringIO(), fout=io.StringIO())


def test_user_permission_store_is_created_with_private_mode_on_posix(tmp_path, monkeypatch):
    if __import__("os").name == "nt":
        pytest.skip("POSIX permission bits are not available on Windows")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    path = permission_store_path(tmp_path / "repo")
    permissions = Permissions(path)
    permissions.add("shell(ls)")
    assert path.stat().st_mode & 0o777 == 0o600
