"""Group G9 (fixes.md part 10): language adapters."""
from __future__ import annotations

import json
import locale
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from nsoh.adapters.polyglot import (
    CAdapter,
    CppAdapter,
    JavaScriptAdapter,
    MatlabAdapter,
    TypeScriptAdapter,
)
from nsoh.adapters.python_adapter import PythonAdapter
from nsoh.verify import checks

HAS_GCC = shutil.which("gcc") is not None or shutil.which("clang") is not None
HAS_GXX = shutil.which("g++") is not None or shutil.which("clang++") is not None
POSIX = os.name != "nt"


def _names(result):
    return [(s.name, s.kind) for s in result.symbols]


def _verify(tmp_path, changes):
    ctx = SimpleNamespace(root=tmp_path, changes=changes, cache={})
    return checks.AdapterDiagnosticsVerifier().run(ctx)


# --------------------------------------------------------------------------- 10.1

def _c_project(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "include").mkdir()
    (tmp_path / "include" / "util.h").write_text("int util_add(int a, int b);\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    source = tmp_path / "src" / "main.c"
    source.write_text('#include "util.h"\nint main(void) { return util_add(1, 2); }\n', encoding="utf-8")
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "util.h").write_text("int util_add(int a, int b);\n", encoding="utf-8")
    return source


@pytest.mark.skipif(not HAS_GCC, reason="no C compiler")
def test_c_edit_including_project_header_is_not_rejected_without_compile_database(tmp_path):
    source = _c_project(tmp_path)
    # Header lives in vendor/ (not an include/ directory): the compile still cannot find it.
    source.write_text('#include "vendor_only.h"\nint main(void) { return 0; }\n', encoding="utf-8")
    (tmp_path / "vendor" / "vendor_only.h").write_text("int x;\n", encoding="utf-8")
    proposed = '#include "vendor_only.h"\nint main(void) { return x; }\n'
    verdict = _verify(tmp_path, {"src/main.c": (None, proposed)})
    assert not verdict.blocking
    assert "best-effort" in verdict.summary


@pytest.mark.skipif(not HAS_GCC, reason="no C compiler")
def test_c_edit_uses_compile_database_flags(tmp_path):
    source = _c_project(tmp_path)
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "compile_commands.json").write_text(json.dumps([{
        "directory": str(tmp_path),
        "command": f"gcc -Ivendor -DANSWER=42 -c src/main.c -o build/main.o",
        "file": "src/main.c",
    }]), encoding="utf-8")
    proposed = '#include "util.h"\nint main(void) { return util_add(ANSWER, 2); }\n'
    result = CAdapter().diagnostics(source, proposed)
    assert result.ok, result.output
    assert not result.best_effort
    verdict = _verify(tmp_path, {"src/main.c": (None, proposed)})
    assert verdict.ok and verdict.blocking

    broken = '#include "util.h"\nint main(void) { return util_add(ANSWER, 2) }\n'
    result = CAdapter().diagnostics(source, broken)
    assert not result.ok and not result.best_effort
    assert "main.c" in result.diagnostics[0] and ".nsoh-check-" not in result.diagnostics[0]
    verdict = _verify(tmp_path, {"src/main.c": (None, broken)})
    assert not verdict.ok and verdict.blocking


@pytest.mark.skipif(not HAS_GCC, reason="no C compiler")
def test_errors_outside_the_edited_file_do_not_fail_the_edit(tmp_path):
    source = _c_project(tmp_path)
    (tmp_path / "vendor" / "util.h").write_text("int util_add(int a, int b);\nint broken = ;\n", encoding="utf-8")
    (tmp_path / "compile_commands.json").write_text(json.dumps([{
        "directory": str(tmp_path), "arguments": ["gcc", "-Ivendor", "-c", "src/main.c"],
        "file": str(source),
    }]), encoding="utf-8")
    result = CAdapter().diagnostics(source, source.read_text(encoding="utf-8"))
    assert not result.ok and result.best_effort       # advisory: the error is in the header
    verdict = _verify(tmp_path, {"src/main.c": (None, source.read_text(encoding="utf-8"))})
    assert not verdict.blocking


@pytest.mark.skipif(not HAS_GXX, reason="no C++ compiler")
def test_generic_header_language_comes_from_neighbouring_files(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "engine.cpp").write_text('#include "engine.h"\n', encoding="utf-8")
    header = tmp_path / "engine.h"
    proposed = "#pragma once\nnamespace eng { class Engine { public: int run() const { return 1; } }; }\n"
    result = CAdapter().diagnostics(header, proposed)
    assert result.ok, result.output


def test_generic_header_language_decision_uses_cpp_compiler(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "a.cc").write_text("", encoding="utf-8")
    (tmp_path / "b.cc").write_text("", encoding="utf-8")
    observed = {}
    monkeypatch.setattr("nsoh.adapters.polyglot.shutil.which", lambda name: f"/usr/bin/{name}")

    def fake_run(args, **kwargs):
        observed["args"] = args
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run", fake_run)
    assert CAdapter().diagnostics(tmp_path / "x.h", "int f(void);\n").ok
    assert observed["args"][0] == "/usr/bin/clang++"
    assert observed["args"][observed["args"].index("-x") + 1] == "c++"


def test_typescript_diagnostics_use_project_configuration(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "tsconfig.json").write_text('{"compilerOptions": {"strict": true}}', encoding="utf-8")
    (tmp_path / "src").mkdir()
    target = tmp_path / "src" / "app.ts"
    observed = {}
    monkeypatch.setattr("nsoh.adapters.polyglot.shutil.which",
                        lambda name: "/usr/bin/tsc" if name == "tsc" else None)

    def fake_run(args, **kwargs):
        project = Path(args[args.index("-p") + 1])
        observed["config"] = json.loads(project.read_text(encoding="utf-8"))
        observed["candidate"] = Path(observed["config"]["files"][0])
        observed["source"] = observed["candidate"].read_text(encoding="utf-8")
        err = f"src/other.ts(1,1): error TS2304: Cannot find name 'q'.\n".encode()
        return SimpleNamespace(returncode=2, stdout=err, stderr=b"")

    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run", fake_run)
    result = TypeScriptAdapter().diagnostics(target, "export const x: number = 1;\n")
    assert observed["config"]["extends"] == "./tsconfig.json"
    assert observed["source"] == "export const x: number = 1;\n"
    assert not result.ok and result.best_effort      # error lies in another file: advisory only
    assert not list(tmp_path.glob(".nsoh-tsconfig-*"))

    def failing_run(args, **kwargs):
        candidate = Path(json.loads(Path(args[args.index("-p") + 1]).read_text())["files"][0])
        err = f"src/{candidate.name}(1,14): error TS2322: Type 'string' is not assignable.\n"
        return SimpleNamespace(returncode=2, stdout=err.encode(), stderr=b"")

    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run", failing_run)
    result = TypeScriptAdapter().diagnostics(target, "export const x: number = 'a';\n")
    assert not result.ok and not result.best_effort
    assert "app.ts(1,14)" in result.diagnostics[0]


def test_typescript_without_project_is_best_effort(tmp_path, monkeypatch):
    monkeypatch.setattr("nsoh.adapters.polyglot.shutil.which",
                        lambda name: "/usr/bin/tsc" if name == "tsc" else None)

    def fake_run(args, **kwargs):
        name = Path(args[-1]).name
        return SimpleNamespace(returncode=2, stdout=f"{name}(1,20): error TS2307: Cannot find module './x'.\n".encode(),
                               stderr=b"")

    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run", fake_run)
    result = TypeScriptAdapter().diagnostics(tmp_path / "a.ts", "import { y } from './x';\n")
    assert not result.ok and result.best_effort
    verdict = _verify(tmp_path, {"a.ts": (None, "import { y } from './x';\n")})
    assert not verdict.blocking and "best-effort" in verdict.summary


@pytest.mark.parametrize("adapter", [CAdapter(), CppAdapter()])
def test_build_timeout_is_reported_as_error(adapter, tmp_path, monkeypatch):
    monkeypatch.setattr("nsoh.adapters.polyglot.shutil.which", lambda name: f"/usr/bin/{name}")

    def fake_run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))

    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run", fake_run)
    result = adapter.execute(tmp_path / "main.c", tmp_path, timeout=3)
    assert not result.ok
    assert "timed out" in result.output and "timeout" in result.diagnostics[0]


def test_matlab_checkcode_findings_are_read_from_output(tmp_path, monkeypatch):
    monkeypatch.setattr("nsoh.adapters.polyglot.shutil.which",
                        lambda name: "/usr/bin/matlab" if name == "matlab" else None)
    output = {"text": ""}
    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run",
                        lambda args, **kw: SimpleNamespace(returncode=0, stdout=output["text"].encode(), stderr=b""))
    output["text"] = "L 2 (C 9): Parse error at ')': usage might be invalid MATLAB syntax.\n"
    result = MatlabAdapter().diagnostics(tmp_path / "f.m", "function y = f(x)\ny = (x));\nend\n")
    assert not result.ok and "Parse error" in result.diagnostics[0]
    output["text"] = "L 2 (C 3): Terminate statement with semicolon to suppress output (in functions).\n"
    result = MatlabAdapter().diagnostics(tmp_path / "f.m", "function y = f(x)\ny = x\nend\n")
    assert result.ok and "Terminate statement" in result.output


# --------------------------------------------------------------------------- 10.2

def test_cpp_digit_separator_does_not_hide_rest_of_file(tmp_path):
    source = "int big() { return 1'000; }\nint after() { return 2; }\nint last() { return 0x1'F; }\n"
    assert [s.name for s in CppAdapter().parse(tmp_path / "a.cpp", source).symbols] == ["big", "after", "last"]


def test_c_apostrophe_in_preprocessor_line_does_not_hide_rest_of_file(tmp_path):
    source = "#warning don't use this header\nint f(void) { return 0; }\nint g(void) { return 1; }\n"
    assert [s.name for s in CAdapter().parse(tmp_path / "a.c", source).symbols] == ["f", "g"]


def test_cpp_raw_string_is_masked(tmp_path):
    source = ('const char* s = R"x(say "hi ) and } {)x";\n'
              "int g() { return 1; }\n")
    result = CppAdapter().parse(tmp_path / "a.cpp", source)
    assert [(s.name, s.lineno) for s in result.symbols] == [("g", 2)]


def test_cpp_constructor_initialiser_list_and_attributes(tmp_path):
    source = (
        "Foo::Foo(int x) : a(x), b(2) {\n}\n"
        "class Bar {\n public:\n  Bar(int x) : value(x) {}\n  int value;\n};\n"
        "__attribute__((format(printf, 1, 2))) int logf2(const char* f, ...) { return 0; }\n"
        "int cold(void) __attribute__((cold)) {\n  return 0;\n}\n"
    )
    names = [s.name for s in CppAdapter().parse(tmp_path / "a.cpp", source).symbols if s.kind == "method"]
    assert names == ["Foo", "Bar", "logf2", "cold"]


def test_cpp_forward_and_variable_declarations_are_not_classes(tmp_path):
    source = "class Fwd;\nstruct stat st;\nstruct Node *head = 0;\n\n\nstruct Real {\n  int x;\n};\n"
    classes = [(s.name, s.lineno) for s in CppAdapter().parse(tmp_path / "a.cpp", source).symbols
               if s.kind == "class"]
    assert classes == [("Real", 6)]


def test_c_function_reported_on_its_own_line(tmp_path):
    source = "int a(void) { return 0; }\n\n\n/* doc */\nint b(void)\n{\n  return 1;\n}\n"
    symbols = CAdapter().parse(tmp_path / "a.c", source).symbols
    assert [(s.name, s.lineno, s.end_lineno) for s in symbols] == [("a", 1, 1), ("b", 5, 8)]


# --------------------------------------------------------------------------- 10.3

def test_js_symbols_ignore_comments_and_strings(tmp_path):
    source = ("// class Fake and function nope()\n/* function alsoNope() {} */\n"
              "const s = \"class InString\";\nconst t = `function inTemplate() {}`;\n")
    assert JavaScriptAdapter().parse(tmp_path / "a.js", source).symbols == []


def test_js_arrow_without_semicolons_is_not_misattributed(tmp_path):
    source = "const a = (x)\nconst b = () => 1\n"
    assert [(s.name, s.lineno) for s in JavaScriptAdapter().parse(tmp_path / "a.js", source).symbols] == [("b", 2)]


def test_js_generators_bare_arrows_methods_and_ranges(tmp_path):
    source = (
        "function* gen() {\n  yield 1;\n}\n"
        "const inc = x => x + 1\n"
        "class Box {\n"
        "  constructor(v) { this.v = v }\n"
        "  get value() {\n    return this.v\n  }\n"
        "  async load(id) {\n    if (id) { return id }\n  }\n"
        "  static *items() {}\n"
        "  handle = (e) => {\n    return e\n  }\n"
        "}\n"
    )
    symbols = {s.name: s for s in JavaScriptAdapter().parse(tmp_path / "a.js", source).symbols}
    assert set(symbols) == {"gen", "inc", "Box", "constructor", "value", "load", "items", "handle"}
    assert (symbols["gen"].lineno, symbols["gen"].end_lineno) == (1, 3)
    assert symbols["gen"].metadata.get("generator")
    assert symbols["inc"].metadata.get("end_known") is False
    assert (symbols["Box"].lineno, symbols["Box"].end_lineno) == (5, 17)
    assert (symbols["load"].kind, symbols["load"].parent, symbols["load"].end_lineno) == ("method", "Box", 12)
    assert (symbols["handle"].lineno, symbols["handle"].end_lineno) == (14, 16)
    assert "if" not in symbols


def test_ts_typed_arrows_and_interfaces(tmp_path):
    source = ("export const f = (x: number): string => String(x)\n"
              "const g: Handler = async (e: Event) => {\n  return e\n}\n"
              "export interface Config {\n  width: number\n}\n"
              "type Id = string\n")
    symbols = {s.name: s for s in TypeScriptAdapter().parse(tmp_path / "a.ts", source).symbols}
    assert {n: s.kind for n, s in symbols.items()} == {"f": "function", "g": "function",
                                                       "Config": "interface", "Id": "type"}
    assert (symbols["g"].lineno, symbols["g"].end_lineno) == (2, 4)
    assert (symbols["Config"].lineno, symbols["Config"].end_lineno) == (5, 7)


# --------------------------------------------------------------------------- 10.4

def test_matlab_function_without_outputs_is_named_correctly(tmp_path):
    source = "\n\nfunction setup\n  result = compute(1);\nend\nfunction [a, b] = pair(x)\nend\n"
    result = MatlabAdapter().parse(tmp_path / "s.m", source)
    assert [(s.name, s.lineno) for s in result.symbols] == [("setup", 3), ("pair", 6)]


def test_matlab_block_comment_is_ignored(tmp_path):
    source = "%{\nfunction hidden\n%}\nfunction shown\nend\n"
    assert [s.name for s in MatlabAdapter().parse(tmp_path / "s.m", source).symbols] == ["shown"]


def test_matlab_parse_is_fast_on_large_file(tmp_path):
    source = "".join(f"function f{i}\n  disp({i})\nend\n" for i in range(8000))   # ~254 KB, no '='
    started = time.perf_counter()
    result = MatlabAdapter().parse(tmp_path / "big.m", source)
    assert time.perf_counter() - started < 0.5
    assert len(result.symbols) == 8000 and result.symbols[-1].name == "f7999"


# --------------------------------------------------------------------------- 10.5

def test_python_adapter_parse_is_linear(tmp_path):
    source = "".join(f"class C{i}:\n" + "".join(f"    def m{j}(self): pass\n" for j in range(5))
                     for i in range(1500))
    started = time.perf_counter()
    result = PythonAdapter().parse(tmp_path / "big.py", source)
    assert time.perf_counter() - started < 3
    assert len(result.symbols) == 9000
    method = next(s for s in result.symbols if s.name == "m4" and s.parent == "C1499")
    assert method.kind == "method"


def test_python_adapter_parent_is_direct_owner_only(tmp_path):
    source = "class A:\n    def m(self):\n        def inner(): pass\n    class B:\n        def n(self): pass\n"
    got = {(s.name, s.kind, s.parent) for s in PythonAdapter().parse(tmp_path / "a.py", source).symbols}
    assert got == {("A", "class", None), ("m", "method", "A"), ("inner", "function", None),
                   ("B", "method", "A"), ("n", "method", "B")}


def test_c_parser_is_fast_on_large_file(tmp_path):
    source = "".join(f"int f{i}(int x) {{\n    return x + {i};\n}}\n\n" for i in range(40000))
    started = time.perf_counter()
    symbols = CAdapter().parse(tmp_path / "big.c", source).symbols
    assert time.perf_counter() - started < 8
    assert len(symbols) == 40000 and symbols[-1].lineno == 4 * 39999 + 1


# --------------------------------------------------------------------------- 10.6

_FAKE_TOOL = """#!/bin/sh
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "-o" ]; then out="$2"; shift; fi
  shift
done
if [ -n "$out" ]; then
  printf '#!/bin/sh\\nprintf "caf\\\\303\\\\251\\\\n"\\n' > "$out"
  chmod +x "$out"
fi
cat >/dev/null 2>&1 </dev/null
printf 'caf\\303\\251\\n'
printf 'caf\\303\\251\\n' >&2
exit 0
"""


@pytest.fixture
def ascii_locale_with_fake_tools(tmp_path, monkeypatch):
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    for name in ("node", "tsc", "tsx", "gcc", "clang", "g++", "clang++", "clang-format", "matlab", "octave"):
        tool = bin_dir / name
        tool.write_text(_FAKE_TOOL, encoding="utf-8")
        tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin" + os.pathsep + "/bin")
    monkeypatch.setattr(locale, "getencoding", lambda: "ascii", raising=False)
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: "ascii")
    if hasattr(subprocess, "_text_encoding"):
        monkeypatch.setattr(subprocess, "_text_encoding", lambda: "ascii")
    work = tmp_path / "work"
    work.mkdir()
    return work


@pytest.mark.skipif(not POSIX, reason="fake executables are POSIX shell scripts")
def test_adapters_decode_subprocess_output_without_locale(ascii_locale_with_fake_tools, monkeypatch):
    work = ascii_locale_with_fake_tools
    # The simulation must actually break locale-dependent text-mode capture, or the test proves nothing. Faking the
    # locale only reaches subprocess's internals on some Python versions (3.10 has no locale.getencoding and no
    # subprocess._text_encoding), so the check does not depend on that: any process started in text mode without an
    # explicit encoding is recorded and fails the test, on every supported Python and whatever the runner's locale is.
    text_mode_calls = []
    real_popen = subprocess.Popen

    class RecordingPopen(real_popen):
        def __init__(self, *args, **kwargs):
            if (kwargs.get("text") or kwargs.get("universal_newlines")) and not kwargs.get("encoding"):
                text_mode_calls.append(args[0] if args else kwargs.get("args"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", RecordingPopen)
    try:                                  # what a locale-dependent adapter would do (it raises where the locale fake works)
        subprocess.run([shutil.which("node")], capture_output=True, text=True)
    except UnicodeDecodeError:
        pass
    assert len(text_mode_calls) == 1, "the recorder must see locale-dependent text-mode calls"
    text_mode_calls.clear()
    files = {}
    for name, body in (("a.js", "1;"), ("a.ts", "1;"), ("a.c", "int x;"), ("a.cpp", "int x;"), ("a.m", "x = 1;")):
        files[name] = work / name
        files[name].write_text(body, encoding="utf-8")
    calls = [
        lambda: JavaScriptAdapter().diagnostics(files["a.js"], "1;"),
        lambda: JavaScriptAdapter().execute(files["a.js"], work, timeout=10),
        lambda: TypeScriptAdapter().diagnostics(files["a.ts"], "1;"),
        lambda: TypeScriptAdapter().execute(files["a.ts"], work, timeout=10),
        lambda: CAdapter().diagnostics(files["a.c"], "int x;"),
        lambda: CAdapter().format(files["a.c"], "int x;"),
        lambda: CAdapter().execute(files["a.c"], work, timeout=10),
        lambda: CppAdapter().diagnostics(files["a.cpp"], "int x;"),
        lambda: CppAdapter().format(files["a.cpp"], "int x; // caf\u00e9"),
        lambda: CppAdapter().execute(files["a.cpp"], work, timeout=10),
        lambda: MatlabAdapter().diagnostics(files["a.m"], "x = 1;"),
        lambda: MatlabAdapter().execute(files["a.m"], work, timeout=10),
    ]
    for call in calls:
        result = call()
        assert "caf\u00e9" in (result.output + " ".join(result.diagnostics)), result
    assert text_mode_calls == [], f"adapters started processes in locale-dependent text mode: {text_mode_calls}"


def test_python_adapter_output_does_not_depend_on_locale(tmp_path, monkeypatch):
    monkeypatch.setattr(locale, "getencoding", lambda: "ascii", raising=False)
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: "ascii")
    if hasattr(subprocess, "_text_encoding"):
        monkeypatch.setattr(subprocess, "_text_encoding", lambda: "ascii")
    script = tmp_path / "s.py"
    script.write_text("import sys\nsys.stdout.buffer.write('caf\\u00e9\\n'.encode('utf-8'))\n", encoding="utf-8")
    result = PythonAdapter().execute(script, tmp_path, timeout=30)
    assert result.ok and "caf\u00e9" in result.output
