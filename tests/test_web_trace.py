"""Locked acceptance tests for the WEB_ACCESS_SPEC.md task. The agent must NOT edit this file or scripts/webtrace.py.

They make "I did everything the spec says" a checkable claim:
  * the requirement ledger WEB_TRACE.md still contains every requirement, word for word, with its due phase;
  * every row marked DONE cites evidence that really exists (file, symbol, a test that really asserts something);
  * phases are completed one at a time, in order, and a phase gate only passes when every earlier row is DONE;
  * the W0 deliverables are real (baseline counts, file plan) and the hard-rule checklist is not ticked early;
  * hard rules that a machine can check are checked (stdlib-only package, no new dependencies, no Google/Bing scraping);
  * nsoh/web contains only the modules of the spec, and each appears only once the previous phase is complete.
Phase gate:  NSOH_TRACE_PHASE=W3 python -m pytest tests/test_web_trace.py -q   (without the variable the gate test is skipped).
After the spec or the protected files legitimately change, the human regenerates the constants:  python scripts/webtrace.py --write
"""
from __future__ import annotations

import ast
import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_s = importlib.util.spec_from_file_location("webtrace", ROOT / "scripts" / "webtrace.py")
wt = importlib.util.module_from_spec(_s)
sys.modules["webtrace"] = wt
_s.loader.exec_module(wt)

# BEGIN GENERATED (python scripts/webtrace.py --write)
SPEC_SHA256 = "4c7e56e53e0e02cfdb6a01af98b43255c09051370b33889701ef7073f9148702"
TOOLING_SHA256 = "13c1381ae1788534d16336220c86c1136c3ab89f29ce21a5ea2ee013eccd289a"
PROTOCOL_SHA256 = "24e641ef91a8732d166e0231575c2709c3337bb4692cb0b6adafc2c49b235cc0"
ROW_COUNT = 121
REQ_SHA256 = "8dd0154b51308c0835e30db52eaf8e7bf9947d01c8c16e7baa0a628521fb56c3"
BASELINE_VERSION = "0.4.1"
PROTECTED = {
    "nsoh/isolation.py": "e0f189520f0204d7ecfacf9cdce70c9864c528c8de3f61f6d417c5fac53ae3c1",
    "nsoh/sensitive.py": "873fafa952f1f186cc7e4065123ff6efbe46b4ea22c81923482e1ccb00d2afe2",
    "nsoh/shell.py": "197c0603e616d8406a6c521f3e723ad3a14f7a51e2b37bfc39c5e30d1afe3145",
    "nsoh/patching/__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "nsoh/patching/edits.py": "a096fefe19b984e977e68f4058aee8d0f91b240e72d658d5b5e95b7b0b679580",
    "nsoh/patching/sandbox.py": "00b8d1827fd315fdd6bac2f87e1679cddde501df07f2a534d8152d81a22f0f31",
    "nsoh/verify/__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "nsoh/verify/base.py": "98a4a8c50e0000aabff62c33a43ee6d4ef5b1acbaccb77379ec71f4a9658a54c",
    "nsoh/verify/checks.py": "47e82d39ab3b729e7ffc5a40f1262d8af9242177de62b3a75c2acd04fb621810",
    "nsoh/verify/traceback.py": "4f6bd10aa87a794d9d8f38e2f94d5fc288dd10783db80e2fd15d354dbadcbc92",
}
# END GENERATED

STATUSES = {"TODO", "DONE", "BLOCKED"}
KEYS = ("impl", "test", "doc", "note", "gate", "reason")
PHASE_N = {f"W{i}": i for i in range(10)}
MODULE_PHASE = {"__init__": 1, "policy": 1, "net": 2, "extract": 3, "cache": 4, "browse": 4, "search": 5, "tools": 7}   # spec section 3 / section 4


def rows():
    return wt.parse_ledger((ROOT / "WEB_TRACE.md").read_text(encoding="utf-8"))


def tokens(evidence: str) -> list[tuple[str, str]]:
    out: list[list[str]] = []
    for part in re.split(r";\s+", evidence.strip()):
        m = re.match(rf"^({'|'.join(KEYS)})=(.*)$", part, re.DOTALL)
        if m:
            out.append([m.group(1), m.group(2).strip()])
        elif out:
            out[-1][1] += "; " + part
    return [(k, v) for k, v in out]


def py_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(n.name)
        elif isinstance(n, ast.Assign):
            names.update(t.id for t in n.targets if isinstance(t, ast.Name))
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            names.add(n.target.id)
    return names


def real_test(path: Path, name: str) -> str:
    """'' when `name` is a genuine test in `path`, else the reason it is not."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as e:
        return f"cannot parse {path.name}: {e}"
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
            deco = " ".join(ast.unparse(d) for d in n.decorator_list)
            if re.search(r"skip|xfail", deco):
                return f"{name} is skipped or xfail"
            asserts = any(isinstance(x, ast.Assert) for x in ast.walk(n)) or any(
                isinstance(x, ast.Call) and re.search(r"raises|warns|assert", ast.unparse(x.func)) for x in ast.walk(n))
            return "" if asserts else f"{name} contains no assert / pytest.raises"
    return f"no function {name} in {path.name}"


def where_to_work() -> str:
    """One sentence for the agent: which phase it is really in, which rows are open, and what to do now."""
    rs = rows()
    cur = next((n for n in range(10) if any(PHASE_N[r["due"]] == n and r["status"] != "DONE" for r in rs)), 9)
    open_rows = [r for r in rs if PHASE_N[r["due"]] == cur and r["status"] != "DONE"]
    nxt = f" Next row: [{open_rows[0]['id']}] {open_rows[0]['req'][:150]}" if open_rows else ""
    return (f"THE CURRENT PHASE IS W{cur} (open rows: {', '.join(r['id'] for r in open_rows[:8]) or 'none'}).{nxt} "
            f"Do those rows now (WEB_EXEC_PROTOCOL.md section 3); do not start later phases.")


def evidence_problems(r: dict) -> list[str]:
    toks, bad = tokens(r["ev"]), []
    keys = [k for k, _ in toks]
    if r["status"] == "BLOCKED":
        return [] if "reason" in keys else ["BLOCKED needs reason=<why> (and an ask_user call)"]
    for k, v in toks:
        if k in ("impl", "test"):
            path, _, sym = v.partition("::")
            f = ROOT / path
            if not sym or not f.is_file():
                bad.append(f"{k}={v}: file or ::symbol missing")
            elif k == "test":
                if not path.startswith("tests/") or path.endswith("test_web_trace.py"):
                    bad.append(f"test={v}: must be a test in tests/ other than test_web_trace.py")
                elif (why := real_test(f, sym)):
                    bad.append(f"test={v}: {why}")
            elif f.suffix == ".py" and sym.split(".")[-1] not in py_names(f):
                bad.append(f"impl={v}: no such def/class/constant in {path}")
            elif f.suffix != ".py" and sym not in f.read_text(encoding="utf-8", errors="replace"):
                bad.append(f"impl={v}: text not found in {path}")
        elif k == "doc":
            path, _, text = v.partition("#")
            f = ROOT / path
            if not f.is_file() or not text.strip() or wt.norm(text).lower() not in wt.norm(f.read_text(encoding="utf-8", errors="replace")).lower():
                bad.append(f"doc={v}: file missing or text not found")
    kind, n_tests = r["kind"], len({v for k, v in toks if k == "test"})
    if kind == "code" and not ({"impl", "test"} <= set(keys)):
        bad.append("code rows need impl=... and test=...")
    if kind == "doc" and "doc" not in keys:
        bad.append("doc rows need doc=...")
    if kind == "proc" and not (("note" in keys) and ({"impl", "test", "doc"} & set(keys))):
        bad.append("proc rows need note=... plus one of impl/test/doc")
    if kind == "proc" and any(k == "note" and len(v) < 25 for k, v in toks):
        bad.append("note= is too short to explain anything")
    if kind == "gate" and ("gate", r["due"]) not in toks:
        bad.append(f"gate rows need gate={r['due']}")
    need = len(wt.clauses(r["req"])) if kind == "code" and r["clauses"] else 0
    if need and n_tests < need:
        bad.append(f"row has {need} clauses and needs {need} different tests, evidence cites {n_tests}")
    return bad


# ---------------------------------------------------------------- the ledger is complete, verbatim and locked
def test_spec_and_tooling_are_unmodified():
    assert wt.sha_file(ROOT / "WEB_ACCESS_SPEC.md") == SPEC_SHA256, "WEB_ACCESS_SPEC.md changed; only the human may change it (then run scripts/webtrace.py --write)"
    assert wt.sha_file(ROOT / "scripts" / "webtrace.py") == TOOLING_SHA256, "scripts/webtrace.py was modified"
    assert wt.sha_file(ROOT / "WEB_EXEC_PROTOCOL.md") == PROTOCOL_SHA256, "WEB_EXEC_PROTOCOL.md was modified"


def test_ledger_has_every_requirement_word_for_word():
    rs = rows()
    assert len(rs) == ROW_COUNT, f"ledger has {len(rs)} rows, expected {ROW_COUNT}: rows were added or deleted"
    assert len({r["id"] for r in rs}) == len(rs)
    body = "\n".join(f"{r['id']}\t{r['due']}\t{r['kind']}\t{r['req']}" for r in rs)
    assert wt.sha(body) == REQ_SHA256, "a REQ line, kind or due phase was edited; only status lines may change"
    spec = wt.norm((ROOT / "WEB_ACCESS_SPEC.md").read_text(encoding="utf-8"))
    for r in rs:
        assert wt.norm(r["req"]) in spec, f"{r['id']} is not a verbatim quotation of the spec"
        cl = wt.clauses(r["req"]) if r["kind"] == "code" else []
        expected = ("  CLAUSES: " + " ".join(f"({chr(97 + i)}) {c}" for i, c in enumerate(cl))) if cl else ""
        assert r["clauses"] == expected, f"{r['id']}: CLAUSES line was edited"


def test_status_lines_are_well_formed():
    for r in rows():
        assert r["status"] in STATUSES, f"{r['id']}: status must be TODO, DONE or BLOCKED, not {r['status']!r}"
        if r["status"] == "TODO":
            assert r["ev"].strip() == "-", f"{r['id']}: a TODO row has evidence"
        else:
            assert r["ev"].strip() not in ("", "-"), f"{r['id']}: {r['status']} needs evidence"


def test_every_done_row_cites_evidence_that_really_exists():
    problems = {r["id"]: evidence_problems(r) for r in rows() if r["status"] in ("DONE", "BLOCKED")}
    problems = {k: v for k, v in problems.items() if v}
    assert not problems, "fabricated or incomplete evidence: " + " | ".join(f"{k}: {'; '.join(v)}" for k, v in problems.items())


# ---------------------------------------------------------------- one phase at a time
def test_phases_are_completed_in_order_and_gates_are_honest():
    rs = rows()
    by_id = {r["id"]: r for r in rs}
    gate = {int(r["id"][4:]) - 1: r for r in rs if r["id"].startswith("PHS-")}          # W0 .. W9
    for r in rs:
        n = PHASE_N[r["due"]]
        if r["status"] == "DONE" and n > 0:
            assert gate[n - 1]["status"] == "DONE", (
                f"{r['id']} (due {r['due']}) is DONE but phase W{n - 1} is not complete: one phase at a time. {where_to_work()}")
    for n, g in gate.items():
        if g["status"] == "DONE":
            open_rows = [r["id"] for r in rs if PHASE_N[r["due"]] <= n and r["status"] != "DONE"]
            assert not open_rows, f"gate W{n} is DONE but these rows due by W{n} are not: {open_rows}"
    assert by_id


def test_w0_deliverables_are_real():
    if {r["id"]: r["status"] for r in rows()}["PHS-01"] != "DONE":
        return
    text = (ROOT / "WEB_PROGRESS.md").read_text(encoding="utf-8")
    base = re.search(r"^##+ Baseline\s*\n(.*?)(?=^##|\Z)", text, re.DOTALL | re.MULTILINE)
    plan = re.search(r"^##+ File plan\s*\n(.*?)(?=^##|\Z)", text, re.DOTALL | re.MULTILINE)
    assert base and re.search(r"\b\d+\s+passed\b", base.group(1)), "W0 needs a '## Baseline' section with the real pass/fail counts of one full-suite run"
    assert plan and all(m in plan.group(1) for m in ("policy.py", "net.py", "extract.py", "cache.py", "search.py", "browse.py", "tools.py")), \
        "W0 needs a '## File plan' section naming every module of the spec"


def test_hard_rule_checklist_is_not_ticked_before_the_final_audit():
    if {r["id"]: r["status"] for r in rows()}["PHS-10"] == "DONE":
        return
    text = (ROOT / "WEB_PROGRESS.md").read_text(encoding="utf-8")
    m = re.search(r"^##+ [^\n]*HARD RULES[^\n]*\n(.*?)(?=^##|\Z)", text, re.DOTALL | re.MULTILINE | re.IGNORECASE)
    assert not (m and re.search(r"^\s*-\s*\[[xX]\]", m.group(1), re.MULTILINE)), "the HARD RULES checklist may only be ticked at W9"


# ---------------------------------------------------------------- hard rules a machine can check
def test_web_package_imports_only_the_standard_library_and_nsoh():
    web = ROOT / "nsoh" / "web"
    allowed = set(sys.stdlib_module_names) | {"nsoh", "__future__"}
    for f in sorted(web.rglob("*.py")) if web.is_dir() else []:
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""] if isinstance(n, ast.ImportFrom) and n.level == 0 else []
            for m in mods:
                assert m.split(".")[0] in allowed, (
                    f"{f.relative_to(ROOT).as_posix()} imports third-party module {m!r}. The spec allows the standard library only "
                    f"(hard rule 1): use urllib.request / http.client / ssl / socket / html.parser / sqlite3 instead, then send the file again")


def test_no_new_runtime_dependencies():
    assert re.search(r"^dependencies\s*=\s*\[\s*\]", (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.MULTILINE), "pyproject.toml gained runtime dependencies"


def test_search_providers_are_exactly_the_ones_in_the_spec():
    f = ROOT / "nsoh" / "web" / "search.py"
    if not f.is_file():
        return
    text = f.read_text(encoding="utf-8")
    assert not re.search(r"google\.com|bing\.com|googleapis\.com", text, re.IGNORECASE), "search.py scrapes Google/Bing; the spec lists SearXNG, Brave API and DuckDuckGo HTML only"
    if {r["id"]: r["status"] for r in rows()}["PHS-06"] == "DONE":
        for needle in ("html.duckduckgo.com", "wikipedia.org", "arxiv.org", "pypi.org", "api.github.com", "api.stackexchange.com", "NSOH_BRAVE_API_KEY", "web_searx_url"):
            assert needle in text, f"search.py is missing {needle}, required by spec section 3.3"


def test_web_modules_exist_only_in_their_phase_and_only_those_in_the_spec():
    web = ROOT / "nsoh" / "web"
    if not web.is_dir():
        return
    status = {r["id"]: r["status"] for r in rows()}
    for f in sorted(web.rglob("*.py")):
        rel = f.relative_to(web).as_posix()
        assert f.parent == web and f.stem in MODULE_PHASE, f"nsoh/web/{rel} is not a module of the spec (allowed: {sorted(MODULE_PHASE)}). Do not create it."
        n = MODULE_PHASE[f.stem]
        assert status[f"PHS-{n:02d}"] == "DONE", (
            f"nsoh/web/{rel} is a phase-W{n} module and may not exist yet: it is too early to write it. Your write was rolled back, so the "
            f"file does not exist; do NOT retry it. {where_to_work()}")


# ---------------------------------------------------------------- phase gate (opt-in)
@pytest.mark.skipif(not os.environ.get("NSOH_TRACE_PHASE"), reason="set NSOH_TRACE_PHASE=W0..W9 to run a phase gate")
def test_phase_gate_every_row_due_so_far_is_done_and_protected_code_is_untouched():
    phase = os.environ["NSOH_TRACE_PHASE"].strip().upper()
    assert phase in PHASE_N, f"NSOH_TRACE_PHASE must be one of {sorted(PHASE_N)}"
    own_gate = f"PHS-{PHASE_N[phase] + 1:02d}"          # set to DONE only AFTER this gate passes
    open_rows = [f"{r['id']}({r['due']},{r['status']})" for r in rows()
                 if PHASE_N[r["due"]] <= PHASE_N[phase] and r["status"] != "DONE" and r["id"] != own_gate]
    assert not open_rows, f"{len(open_rows)} rows due by {phase} are not DONE: {open_rows[:25]}"
    stubs = [f"{f.relative_to(ROOT).as_posix()}:{i}" for f in sorted((ROOT / "nsoh" / "web").rglob("*.py")) if (ROOT / "nsoh" / "web").is_dir()
             for i, ln in enumerate(f.read_text(encoding="utf-8").split("\n"), 1)
             if re.search(r"NotImplementedError|#\s*(TODO|FIXME|XXX)|^\s*\.\.\.\s*$|^\s*pass\s*(#.*)?$", ln)]
    assert not stubs, f"stubs or placeholders left in nsoh/web: {stubs[:10]}"
    version = re.search(r'__version__ = "([^"]+)"', (ROOT / "nsoh" / "__init__.py").read_text(encoding="utf-8")).group(1)
    assert version == BASELINE_VERSION, "__version__ was bumped"
    assert wt.protected_hashes(ROOT) == PROTECTED, "a protected file (verify/, patching/, isolation, sensitive, shell) was modified"
