from types import SimpleNamespace

from nsoh.cli import main
from nsoh.core.repl import Repl
from nsoh.utilities.config import HarnessConfig
from nsoh.web.policy import web_access_enabled


def _web_command(cfg, session=None, perms=None):
    output = []
    repl = Repl.__new__(Repl)
    repl.cfg = cfg
    repl.session = session or SimpleNamespace(web_fetches={})
    repl.perms = perms or SimpleNamespace(allow=[], deny=[])
    repl.p = output.append
    return repl, output


def test_web_command_on_and_off_persist_user_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    cfg = HarnessConfig.load(tmp_path / "repo")
    repl, output = _web_command(cfg)

    Repl.slash(repl, "/web on")
    assert web_access_enabled(cfg)
    assert "on" in output[-1].casefold()

    Repl.slash(repl, "/web off")
    assert not web_access_enabled(cfg)
    assert "off" in output[-1].casefold()


def test_web_command_status_reports_provider_cache_and_rules(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    cfg = HarnessConfig.load(tmp_path / "repo")
    session = SimpleNamespace(
        web_fetches={"https://docs.example.com/": {"url": "https://docs.example.com/"}},
        web_cache_hits=2,
        web_cache_misses=1,
    )
    perms = SimpleNamespace(
        allow=["web(docs.example.com)"],
        deny=["web(private.example.com)"],
    )
    repl, output = _web_command(cfg, session, perms)

    Repl.slash(repl, "/web status")
    status = output[-1].casefold()
    assert "provider" in status
    assert "cache" in status
    assert "1" in status
    assert "66" in status or "2/3" in status
    assert "web(docs.example.com)" in status
    assert "web(private.example.com)" in status


def test_global_web_flag_is_parsed_and_enabled_for_chat(tmp_path, monkeypatch):
    import nsoh.core.repl as repl_module
    from nsoh import cli

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    captured = {}

    class FakeRepl:
        def __init__(self, cfg, *args, **kwargs):
            self.cfg = cfg

        def start(self, warm=True):
            captured["enabled"] = web_access_enabled(self.cfg)

    monkeypatch.setattr(repl_module, "Repl", FakeRepl)
    monkeypatch.setattr(cli, "_llm", lambda cfg, tel: object())
    main(["--repo", str(tmp_path), "--web", "chat", "--no-warm"])

    assert captured == {"enabled": True}


def test_repl_times_web_tool_invocations(tmp_path):
    from dataclasses import replace

    from nsoh.tools.builtin import default_registry
    from nsoh.tools.registry import ToolResult
    from nsoh.utilities.telemetry import Telemetry

    tel = Telemetry()
    repl = Repl.__new__(Repl)
    repl.tel = tel
    repl.reg = default_registry()
    tool = repl.reg.tools["web_search"]
    repl.reg.tools["web_search"] = replace(
        tool, fn=lambda args, ctx: ToolResult(True, "mocked result")
    )
    repl._time_web_tools()

    repl.reg.tools["web_search"].fn({}, None)
    assert "web" in tel.phase
    assert tel.phase["web"] >= 0


def test_repl_web_fetch_timing_updates_cache_hit_rate(tmp_path):
    from dataclasses import replace

    from nsoh.tools.builtin import default_registry
    from nsoh.tools.registry import ToolResult
    from nsoh.utilities.telemetry import Telemetry

    session = SimpleNamespace(web_fetches={"https://docs.example.com/": {}})
    tel = Telemetry()
    repl = Repl.__new__(Repl)
    repl.tel = tel
    repl.reg = default_registry()
    tool = repl.reg.tools["web_fetch"]
    repl.reg.tools["web_fetch"] = replace(
        tool,
        fn=lambda args, ctx: ToolResult(
            True,
            "[web] untrusted content from docs.example.com",
            display="[web] untrusted content from docs.example.com\n"
            "[web] https://docs.example.com/ | HTTP 200 | text/plain | fetched "
            "2026-01-01T00:00:00Z | page 1/1 | cache: hit",
        ),
    )
    repl._time_web_tools()

    ctx = SimpleNamespace(session=session)
    repl.reg.tools["web_fetch"].fn({}, ctx)
    assert tel.phase["web"] >= 0
    assert session.web_cache_hits == 1
