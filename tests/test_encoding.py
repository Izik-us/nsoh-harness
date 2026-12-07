"""v0.4: the UnicodeEncodeError fix. Every test here would have crashed v0.3 on a Windows (cp1252) machine."""
import codecs
import io
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from nsoh import textio as T
from nsoh.config import HarnessConfig
from nsoh.llm.client import ScriptedLLM
from nsoh.patching.edits import Edit, apply_edits
from nsoh.shell import run_shell
from nsoh.util import run
from nsoh.workspace import Workspace

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name,raw", [
    ("utf8", "≈ naïve 日本語\n".encode()),
    ("utf8-bom", b"\xef\xbb\xbf" + "≈ x\r\n".encode()),
    ("cp1252", "café ‘q’\r\n".encode("cp1252")),
    ("utf16-bom", "≈ hi\n".encode("utf-16")),
    ("utf16-nobom", "hello ≈ world\n".encode("utf-16-le")),
    ("utf16-be-bom", b"\xfe\xff" + "≈ be\n".encode("utf-16-be")),
    ("shift-jis", ("日本語のテキストです。これはテスト用のファイルです。\n" * 3).encode("shift_jis")),
    ("garbage", b"abc\xff\xfe\x80 def\n"),
    ("empty", b""),
])
def test_every_encoding_roundtrips_byte_for_byte(tmp_path, name, raw):
    p = tmp_path / name
    p.write_bytes(raw)
    tf = T.read_file(p)
    assert "\r" not in tf.text                        # in-memory text always uses \n
    T.write_file(p, tf)
    assert p.read_bytes() == raw


def test_python_coding_cookie_is_honoured(tmp_path):
    p = tmp_path / "m.py"
    p.write_bytes(b"# -*- coding: latin-1 -*-\nx = '\xe9\xe8'\n")
    tf = T.read_file(p)
    assert tf.text.endswith("x = 'éè'\n")
    assert tf.encoding.lower().replace("_", "-") in {
        "iso8859-1", "iso-8859-1", "latin-1", "latin1",
    }


def test_unencodable_new_text_upgrades_to_utf8_and_says_so(tmp_path):
    p = tmp_path / "a.py"
    p.write_bytes("x = 'café'\r\n".encode("cp1252"))
    notes = []
    apply_edits(tmp_path, [Edit("a.py", "x = 'café'", "x = 'café ≈'")], notes=notes)
    assert p.read_bytes() == "x = 'café ≈'\r\n".encode("utf-8")
    assert any("utf-8" in note.casefold() for note in notes)


def test_ambiguous_detector_cannot_override_windows_ansi_for_cp1252_edits(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_bytes("x = 'café'\r\n".encode("cp1252"))
    monkeypatch.setattr(T, "_ansi_codepage", lambda: "cp1252")
    monkeypatch.setattr(T, "_detector", lambda _data: "cp437")

    notes = []
    apply_edits(tmp_path, [Edit("a.py", "x = 'café'", "x = 'café ≈'")], notes=notes)

    assert p.read_bytes() == "x = 'café ≈'\r\n".encode("utf-8")
    assert any("utf-8" in note.casefold() for note in notes)


def test_crlf_and_encoding_survive_an_edit(tmp_path):
    p = tmp_path / "b.py"
    p.write_bytes("# -*- coding: cp1252 -*-\r\ndef f():\r\n    return 'é'\r\n".encode("cp1252"))
    apply_edits(tmp_path, [Edit("b.py", "def f():\n    return 'é'", "def f():\n    return 'è'")])   # model sends \n
    assert p.read_bytes() == "# -*- coding: cp1252 -*-\r\ndef f():\r\n    return 'è'\r\n".encode("cp1252")


def test_scrub_and_json_state_files(tmp_path):
    bad = "ok \ud800 lone surrogate ≈"
    assert "\ud800" not in T.scrub(bad)
    T.write_json(tmp_path / "s.json", {"x": bad})
    assert T.read_json(tmp_path / "s.json")["x"].endswith("≈")
    assert "≈".encode() in (tmp_path / "s.json").read_bytes()          # UTF-8 on disk, not cp1252


def test_safeout_never_raises_on_legacy_streams():
    raw = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    out = T.SafeOut(raw)
    out.write("≈ █ ✓ — ok\n")
    raw.flush()
    text = raw.buffer.getvalue().decode("cp1252")
    assert "ok" in text


def test_subprocess_prefers_ansi_before_oem_for_ambiguous_bytes(monkeypatch):
    monkeypatch.setattr(T, "_ansi_codepage", lambda: "cp1252")
    monkeypatch.setattr(T, "_oem_codepage", lambda: "cp437")
    assert T.decode_line(b"x\xe9y") == "xéy"


def test_subprocess_output_in_other_encodings_is_decoded_not_fatal(tmp_path):
    rc, out = run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'caf\\xe9 \\xff ok')"], tmp_path)
    assert rc == 0 and "caf" in out and out.endswith("ok")
    r = run_shell(f'"{sys.executable}" -c "import sys; sys.stdout.buffer.write(bytes([120, 233, 121, 10]))"', tmp_path, 30)
    assert r.rc == 0 and "x" in r.output and "y" in r.output


def test_patches_are_byte_exact_for_non_utf8_files(tmp_path):
    repo = tmp_path / "r"
    (repo / "pkg").mkdir(parents=True)
    (repo / ".nsoh").mkdir()
    (repo / "pkg" / "__init__.py").write_text("")
    (repo / "pkg" / "old.py").write_bytes("# caf\xe9\ndef f():\n    return 1\n".encode("latin-1"))
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "core.autocrlf", "true"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=n", "commit", "-qm", "i"], cwd=repo, check=True)
    cfg = HarnessConfig.load(repo)
    ws = Workspace(cfg, ScriptedLLM([{}]))
    r = ws.try_edits([Edit("pkg/old.py", "return 1", "return 2")], title="t")
    assert r["ok"], r["verdicts"]
    ok, msg = ws.apply_to_repo()
    ws.close()
    assert ok, msg
    assert (repo / "pkg" / "old.py").read_bytes() == "# caf\xe9\ndef f():\n    return 2\n".encode("latin-1")


SCRIPT = textwrap.dedent('''
    import sys, json
    from pathlib import Path
    from nsoh.config import HarnessConfig
    from nsoh.llm.client import ScriptedLLM
    from nsoh.repl import Repl
    from nsoh.telemetry import Telemetry
    from nsoh.textio import setup_stdio
    setup_stdio()
    repo = Path(sys.argv[1])
    cfg = HarnessConfig.load(repo)
    act = lambda tool, args=None: {"thought": "reading ≈ now", "graph": [], "action": {"tool": tool, "args": args or {}}}
    llm = ScriptedLLM([{"queries": ["f"]}, act("read_symbol", {"symbol": "pkg/m.py::f"}), act("grep", {"pattern": "≈"}),
                       act("repo_map"), act("final", {"answer": "done ≈ 日本"})])
    lines = iter(["look at f", "/share " + str(repo / "share.md"), "/quit"])
    Repl(cfg, llm, Telemetry(), sys.stdout, lambda p="": next(lines), color=False).start(warm=False)
''')


def test_windows_like_environment_end_to_end(tmp_path):
    """cp1252 stdout, ASCII locale, no UTF-8 mode: the exact setting that raised
    UnicodeEncodeError: 'charmap' codec can't encode character '\\u2248' in v0.3."""
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / ".nsoh").mkdir()
    (repo / "pkg" / "__init__.py").write_text("from .m import f\n", encoding="utf-8")
    (repo / "pkg" / "m.py").write_text('def f(x):\n    """Return x ≈ 2 — café 日本"""\n    return x\n', encoding="utf-8")
    (repo / "pkg" / "legacy.py").write_bytes(b"# -*- coding: cp1252 -*-\r\ndef g():\r\n    return 'caf\xe9'\r\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    script = tmp_path / "drive.py"
    script.write_text(SCRIPT, encoding="utf-8")
    env = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252", "PYTHONPATH": str(ROOT)}
    p = subprocess.run([sys.executable, str(script), str(repo)], capture_output=True, env=env, timeout=120)
    err = p.stderr.decode("utf-8", "replace")
    assert p.returncode == 0 and "UnicodeEncodeError" not in err and "Traceback" not in err, err
    out = p.stdout.decode("utf-8", "replace")
    assert "done" in out and "error:" not in out
    sess = next((repo / ".nsoh" / "sessions").glob("*.json"))
    assert "≈" in json.loads(sess.read_text(encoding="utf-8"))["steps"][0]["obs"]
    assert "≈" in (repo / "share.md").read_text(encoding="utf-8")


def test_child_env_removes_credential_variables_from_environment_and_overrides(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "host-key")
    monkeypatch.setenv("GITHUB_TOKEN", "host-token")
    monkeypatch.setenv("APP_SECRET_VALUE", "host-secret")
    monkeypatch.setenv("DB_PASSWORD", "host-password")
    monkeypatch.setenv("NORMAL_SETTING", "visible")
    result = T.child_env({
        "CUSTOM_ACCESS_KEY": "override-key",
        "CUSTOM_TOKEN": "override-token",
        "CUSTOM_PASSWORD": "override-password",
        "SAFE_CHILD_VALUE": "visible-child",
    })
    assert not any(any(part in name.casefold() for part in ("key", "token", "secret", "password"))
                   for name in result)
    assert result["NORMAL_SETTING"] == "visible"
    assert result["SAFE_CHILD_VALUE"] == "visible-child"
