import json

import pytest

from nsoh.utilities.mcp_detect import detect_mcp_servers


@pytest.fixture(autouse=True)
def _isolated_appdata(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_detect_repo_and_user_mcp_servers(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()

    _write(
        repo / ".vscode" / "mcp.json",
        {
            "servers": {
                "nsoh": {"type": "stdio", "command": "nsoh", "args": ["--repo", ".", "mcp"]},
                "docs": {"type": "http", "url": "http://localhost:3000/mcp", "env": {"TOKEN": "secret"}},
            }
        },
    )
    _write(repo / ".mcp.json", {"mcpServers": {"db": {"command": "uvx", "args": ["mcp-db"], "disabled": True}}})
    (repo / ".cursor").mkdir()
    (repo / ".cursor" / "mcp.json").write_text("{not json", encoding="utf-8")

    _write(
        home / ".claude.json",
        {
            "mcpServers": {"github": {"type": "http", "url": "https://example.test/mcp"}},
            "projects": {str(repo.resolve()): {"mcpServers": {"project-srv": {"command": "node", "args": ["srv.js"]}}}},
        },
    )
    _write(home / ".cursor" / "mcp.json", {"mcpServers": {"cursor-user": {"command": "npx", "args": ["-y", "srv"]}}})

    result = detect_mcp_servers(repo, home=home)
    by_name = {s["name"]: s for s in result["servers"]}
    assert set(by_name) == {"nsoh", "docs", "db", "github", "project-srv", "cursor-user"}
    assert by_name["nsoh"]["nsoh"] is True and by_name["nsoh"]["transport"] == "stdio"
    assert by_name["nsoh"]["args"] == ["--repo", ".", "mcp"]
    assert by_name["docs"]["transport"] == "http" and by_name["docs"]["env_keys"] == ["TOKEN"]
    assert "secret" not in json.dumps(result)
    assert by_name["db"]["disabled"] is True
    assert by_name["github"]["scope"] == "user"
    assert by_name["project-srv"]["scope"] == "project"
    assert any(str(repo / ".cursor" / "mcp.json") in e for e in result["errors"])
    assert str(repo / ".vscode" / "mcp.json") in result["checked"]


def test_detect_mcp_servers_empty(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    assert detect_mcp_servers(repo, home=home) == {"servers": [], "checked": [], "errors": []}
