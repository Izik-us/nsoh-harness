"""Direct tests for nsoh/sensitive.py and the CLI entry point (fixes.md 11.6 step 6, 11.7 step 4)."""
import pytest

from nsoh import __version__
from nsoh.cli import main
from nsoh.utilities.sensitive import is_sensitive_path


@pytest.mark.parametrize("path", [
    ".env", ".env.local", "sub/.env", ".ssh/id_rsa", "id_ed25519.pub", ".aws/credentials",
    ".docker/config.json", "certs/server.pem", "keys/API.KEY", "state.sqlite3", "my-credentials.json",
    ".git/config", ".GIT/hooks/pre-commit", "./.netrc", "nested\\.ssh\\known_hosts", "token.json",
])
def test_sensitive_paths_are_detected(path):
    assert is_sensitive_path(path)


@pytest.mark.parametrize("path", [
    "src/app.py", "README.md", "environment.yml", "docs/keys.md", "tests/test_env.py", ".github/workflows/ci.yml",
    "gitignore.txt", "tokens.py",
])
def test_ordinary_paths_are_not_sensitive(path):
    assert not is_sensitive_path(path)


def test_custom_patterns_replace_the_defaults():
    assert is_sensitive_path("data/private.csv", patterns=("data/*.csv",))
    assert not is_sensitive_path(".env", patterns=("data/*.csv",))


def test_cli_version(capsys):
    with pytest.raises(SystemExit) as e:
        main(["--version"])
    assert e.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_cli_rejects_unknown_command(capsys):
    with pytest.raises(SystemExit) as e:
        main(["no-such-command"])
    assert e.value.code != 0


def test_init_adds_state_dir_to_gitignore_once(tmp_path, capsys):
    (tmp_path / ".gitignore").write_text("build/", encoding="utf-8")   # no trailing newline
    main(["--repo", str(tmp_path), "init"])
    main(["--repo", str(tmp_path), "init"])
    lines = (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "build/"
    assert lines.count(".nsoh/") == 1
    assert (tmp_path / ".nsoh" / "constitution.json").exists()


def test_init_respects_an_existing_ignore_entry(tmp_path):
    (tmp_path / ".gitignore").write_text("/.nsoh\n", encoding="utf-8")
    main(["--repo", str(tmp_path), "init"])
    assert (tmp_path / ".gitignore").read_text(encoding="utf-8") == "/.nsoh\n"


def test_init_creates_gitignore_when_missing(tmp_path):
    main(["--repo", str(tmp_path), "init"])
    assert ".nsoh/" in (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines()
