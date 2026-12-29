import io

import pytest

from nsoh.core.ui import Ui
from nsoh.utilities.config import HarnessConfig, JSONFileError
from nsoh.utilities.permissions import Permissions
from nsoh.web.policy import (
    WEB_OFF_MESSAGE,
    set_web_access_enabled,
    web_access_enabled,
)


def test_web_kind_needs_approval_by_default():
    decision, reason = Permissions(None, mode="ask").decide(
        "web", "search:brave python docs"
    )
    assert decision == "ask"
    assert reason == "needs approval"


def test_web_authorize_accepts_search_provider_and_sanitized_url_targets():
    answers = []

    def ask(kind, target, where):
        answers.append((kind, target, where))
        return "a"

    permissions = Permissions(None, mode="ask", ask=ask)
    allowed, reason = permissions.authorize("web", "search:brave python docs", "remote")
    assert allowed
    assert reason == "approved; web(brave) allowed for this session"
    assert permissions.authorize("web", "search:brave another query", "remote")[0]
    assert answers == [("web", "search:brave python docs", "remote")]

    url_permissions = Permissions(None, mode="ask", ask=lambda *_: "a")
    allowed, reason = url_permissions.authorize(
        "web", "https://docs.example.com/guide?utm_source=x", "remote"
    )
    assert allowed
    assert reason == "approved; web(docs.example.com) allowed for this session"
    assert url_permissions.decide("web", "https://sub.docs.example.com/")[0] == "allow"


@pytest.mark.parametrize(
    ("rule", "target", "expected"),
    [
        ("web", "https://example.net/path", "allow"),
        ("web(example.com)", "https://example.com/", "allow"),
        ("web(example.com)", "https://api.example.com/", "allow"),
        ("web(*.python.org)", "https://docs.python.org/3/", "allow"),
        ("web(*.python.org)", "https://python.org/", "ask"),
        ("web(brave)", "search:brave cats", "allow"),
    ],
)
def test_web_rule_specs_match_domains_and_search_providers(rule, target, expected):
    permissions = Permissions(None, mode="ask", allow=[rule])
    assert permissions.decide("web", target)[0] == expected


def test_web_host_matching_uses_suffix_boundaries_not_substrings():
    permissions = Permissions(None, mode="ask", allow=["web(python.org)"])
    assert permissions.decide("web", "https://python.org/")[0] == "allow"
    assert permissions.decide("web", "https://docs.python.org/")[0] == "allow"
    assert permissions.decide("web", "https://python.org.evil.com/")[0] == "ask"
    assert permissions.decide("web", "https://notpython.org/")[0] == "ask"


def test_web_plan_mode_allows_only_a_host_covered_by_an_allow_rule():
    permissions = Permissions(None, mode="plan", allow=["web(example.com)"])
    assert permissions.decide("web", "https://docs.example.com/")[0] == "allow"
    decision, reason = permissions.decide("web", "https://other.example.net/")
    assert decision == "deny"
    assert "plan mode" in reason


def test_web_auto_mode_allows_unmatched_targets_unless_denied():
    permissions = Permissions(None, mode="auto", deny=["web(blocked.example)"])
    assert permissions.decide("web", "https://safe.example/")[0] == "allow"
    assert permissions.decide("web", "https://blocked.example/")[0] == "deny"


def test_web_ask_is_scoped_to_the_first_use_of_each_host_and_provider():
    asked = []

    def ask(kind, target, where):
        asked.append((kind, target, where))
        return "a"

    permissions = Permissions(None, mode="ask", ask=ask)
    assert permissions.authorize("web", "https://one.example.com/a", "remote")[0]
    assert permissions.authorize("web", "https://other.example.net/b", "remote")[0]
    assert permissions.authorize("web", "search:brave python docs", "remote")[0]
    assert permissions.authorize("web", "search:github python docs", "remote")[0]
    assert asked == [
        ("web", "https://one.example.com/a", "remote"),
        ("web", "https://other.example.net/b", "remote"),
        ("web", "search:brave python docs", "remote"),
        ("web", "search:github python docs", "remote"),
    ]


def test_web_permission_without_interactive_approver_is_denied():
    allowed, reason = Permissions(None, mode="ask").authorize(
        "web", "https://example.com/"
    )
    assert not allowed
    assert "no interactive user is attached" in reason


@pytest.mark.parametrize(
    ("target", "expected_rule"),
    [
        ("https://docs.example.com/path", "web(docs.example.com)"),
        ("search:brave python docs", "web(brave)"),
    ],
)
def test_web_permission_prompt_shows_target_and_exact_always_rule(target, expected_rule):
    output = io.StringIO()
    Ui(output, color=False, live=False).permission(
        "web", target, "remote", lambda prompt="": "n"
    )
    prompt = output.getvalue()
    assert target in prompt
    assert expected_rule in prompt


def test_web_switch_is_user_scoped_and_repository_config_cannot_enable_it(tmp_path, monkeypatch):
    user_config = tmp_path / "user-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(user_config))
    repo = tmp_path / "repo"
    state = repo / ".nsoh"
    state.mkdir(parents=True)
    (state / "config.json").write_text(
        '{"web_enabled": true, "web_access_enabled": true}', encoding="utf-8"
    )

    config = HarnessConfig.load(repo)
    assert not hasattr(config, "web_enabled")
    assert config.web_access_path.is_relative_to(user_config)
    assert not config.web_access_path.is_relative_to(repo)
    assert not web_access_enabled(config)

    permissions = Permissions(config.permissions_path)
    permissions.add("web(example.com)")
    assert config.permissions_path.is_relative_to(user_config)
    assert not config.permissions_path.is_relative_to(repo)
    assert Permissions(HarnessConfig.load(repo).permissions_path).allow == [
        "web(example.com)"
    ]

    set_web_access_enabled(config, True)
    assert web_access_enabled(HarnessConfig.load(repo))
    set_web_access_enabled(config, False)
    assert not web_access_enabled(config)
    assert WEB_OFF_MESSAGE == "web access is off: ask the human to run /web on"


def test_web_tuning_config_has_typed_defaults_and_loads_user_values(tmp_path):
    repo = tmp_path / "repo"
    state = repo / ".nsoh"
    state.mkdir(parents=True)
    (state / "config.json").write_text(
        '{"web_timeout": 7.5, "web_max_bytes": 100000, "web_cache_ttl": 90, '
        '"web_max_fetches_per_turn": 4, "web_respect_robots": false, '
        '"web_searx_url": "https://search.example.com/"}',
        encoding="utf-8",
    )

    config = HarnessConfig.load(repo)
    assert config.web_timeout == 7.5
    assert config.web_max_bytes == 100000
    assert config.web_cache_ttl == 90
    assert config.web_max_fetches_per_turn == 4
    assert config.web_respect_robots is False
    assert config.web_searx_url == "https://search.example.com/"

    defaults = HarnessConfig.load(tmp_path / "other")
    assert defaults.web_max_fetches_per_turn == 12
    assert defaults.web_respect_robots is True
    assert not hasattr(defaults, "web_enabled")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("web_timeout", '"fast"'),
        ("web_max_bytes", '"large"'),
        ("web_cache_ttl", "false"),
        ("web_max_fetches_per_turn", "0"),
        ("web_respect_robots", "1"),
        ("web_searx_url", "[]"),
    ],
)
def test_web_tuning_config_rejects_invalid_values(tmp_path, name, value):
    repo = tmp_path / "repo"
    state = repo / ".nsoh"
    state.mkdir(parents=True)
    (state / "config.json").write_text(f'{{"{name}": {value}}}', encoding="utf-8")
    with pytest.raises(JSONFileError):
        HarnessConfig.load(repo)
