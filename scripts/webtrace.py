"""Requirement ledger for WEB_ACCESS_SPEC.md: every requirement of the spec as one row, so nothing can be silently dropped.

    python scripts/webtrace.py --write     (re)create WEB_TRACE.md if missing, merge statuses otherwise, refresh the
                                           locked constants inside tests/test_web_trace.py
    python scripts/webtrace.py --status    per-phase counts of DONE / TODO / BLOCKED rows

Pure stdlib. The agent must not edit this file: tests/test_web_trace.py pins its SHA-256.
"""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC, LEDGER, TESTFILE = ROOT / "WEB_ACCESS_SPEC.md", ROOT / "WEB_TRACE.md", ROOT / "tests" / "test_web_trace.py"
PROTECTED = ["nsoh/isolation.py", "nsoh/sensitive.py", "nsoh/shell.py"]            # + every file in nsoh/verify and nsoh/patching
PHASES = [f"W{i}" for i in range(10)]
PREFIX = {"": "GOAL", "0": "HR", "1": "PP", "2": "TB", "3": "MOD", "3.1": "NET", "3.2": "EXT", "3.3": "SRC", "3.4": "PRM",
          "3.5": "GRD", "3.6": "INT", "4": "PHS", "5": "DOD"}
KIND = {"GOAL": "proc", "HR": "proc", "PP": "proc", "TB": "code", "MOD": "code", "NET": "code", "EXT": "code", "SRC": "code",
        "PRM": "code", "GRD": "code", "INT": "code", "PHS": "gate", "DOD": "proc"}
KIND_OVERRIDE = {"TB-08": "proc", "MOD-01": "proc", "INT-05": "doc", "DOD-05": "doc", "DOD-06": "doc", "PP-01": "doc", "PP-02": "doc", "PP-03": "doc", "PP-04": "doc"}
LABELS = re.compile(r"^(Behaviour contract:|Browsing state.*)$")                 # pure labels: not requirements
ABBR = ("e.g.", "i.e.", "vs.", "etc.")


def norm(text: str) -> str:
    return " ".join(text.split())


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha_file(path: Path) -> str:
    return sha(norm(path.read_text(encoding="utf-8", errors="replace")))


def split_sentences(text: str) -> list[str]:
    """Split at '. ' + capital outside `code spans`; never after an abbreviation."""
    out, start = [], 0
    for m in re.finditer(r"(?<=[.])\s+(?=[A-Z`*(])", text):
        head = text[start:m.start()]
        if head.endswith(ABBR) or text[:m.start()].count("`") % 2 or text[:m.start()].count("**") % 2:
            continue
        out.append(head)
        start = m.end()
    out.append(text[start:])
    return [s.strip() for s in out if s.strip()]


def parse_spec(spec_text: str) -> list[dict]:
    atoms, sec, cur, para = [], "", None, []

    def flush():
        nonlocal cur, para
        if cur:
            atoms.append(cur)
        cur = None
        if para:
            text = " ".join(x.strip() for x in para)
            is_requirement = not text.endswith(":") or "package" in text or "Provider chain" in text or "Specialised" in text
            if is_requirement and not LABELS.match(text):
                atoms.append({"sec": sec, "kind": "para", "text": text})
        para = []

    for i, ln in enumerate(spec_text.split("\n"), 1):
        if ln.startswith("# "):
            flush(); continue
        h = re.match(r"^#{2,3} ([0-9]+(?:\.[0-9]+)?)\.? (.*)", ln)
        if h:
            flush(); sec = h.group(1)
            paren = re.search(r"\((.*)\)\s*$", h.group(2))
            if sec == "0" and paren:
                atoms.append({"sec": "0", "kind": "para", "text": paren.group(1)})
            continue
        num, bul = re.match(r"^(\d+)\. (.*)", ln), re.match(r"^- (.*)", ln)
        if ln.startswith("|"):
            flush()
            if re.match(r"^\|[-| ]+\|$", ln) or re.match(r"^\| (tool|file|phase) \|", ln):
                continue
            atoms.append({"sec": sec, "kind": "tab", "text": ln.strip().strip("|").strip()})
        elif num or bul:
            flush(); cur = {"sec": sec, "kind": "item", "text": num.group(2) if num else bul.group(1)}
        elif ln.startswith(" ") and ln.strip():
            if cur: cur["text"] += " " + ln.strip()
        elif ln.strip():
            if cur: atoms.append(cur); cur = None
            para.append(ln)
        else:
            flush()
    flush()
    return atoms


def build_rows(spec_text: str) -> list[dict]:
    rows, count = [], {}
    for a in parse_spec(spec_text):
        pre = PREFIX[a["sec"]]
        parts = [a["text"]] if a["kind"] == "tab" or len(a["text"]) <= 230 else split_sentences(a["text"])
        for p in parts:
            count[pre] = count.get(pre, 0) + 1
            rid = f"{pre}-{count[pre]:02d}"
            rows.append({"id": rid, "sec": a["sec"] or "intro", "text": p, "kind": KIND_OVERRIDE.get(rid, KIND[pre]), "due": due(rid, a["sec"])})
    return rows


# Phase by which a row must be DONE. Keyed by ID; the default is per section. Printed by --write when a row falls to a default.
DUE_BY_ID = {
    "MOD-01": "W1", "MOD-02": "W2", "MOD-03": "W3", "MOD-04": "W4", "MOD-05": "W5", "MOD-06": "W4", "MOD-07": "W1", "MOD-08": "W7",
    "NET-01": "W1", "NET-02": "W2", "NET-03": "W2", "NET-04": "W2", "NET-05": "W2", "NET-06": "W2", "NET-07": "W2",
    "NET-08": "W2", "NET-09": "W2", "NET-10": "W5", "NET-11": "W2", "NET-12": "W3", "NET-13": "W4",
    "GRD-01": "W1", "GRD-02": "W1", "GRD-04": "W3", "GRD-07": "W4",
    "TB-07": "W4", "TB-12": "W4", "INT-04": "W8", "INT-05": "W9",
    "PP-05": "W9", "PP-06": "W9", "PP-07": "W9",
}
DUE_BY_SECTION = {"": "W9", "0": "W9", "1": "W0", "2": "W7", "3": "W7", "3.1": "W2", "3.2": "W3", "3.3": "W5", "3.4": "W6", "3.5": "W7",
                  "3.6": "W7", "4": "W0", "5": "W9"}


def due(rid: str, sec: str) -> str:
    if rid.startswith("PHS-"):
        return f"W{int(rid[4:]) - 1}"
    return DUE_BY_ID.get(rid, DUE_BY_SECTION[sec])


def clauses(text: str) -> list[str]:
    """Top-level `;` clauses (not inside parentheses, quotes or `code`) of a prose requirement; table rows have none."""
    if " | " in text:
        return []
    parts, depth, quote, tick, start = [], 0, False, False, 0
    for i, ch in enumerate(text):
        if ch == "`":
            tick = not tick
        elif tick:
            continue
        elif ch == '"':
            quote = not quote
        elif quote:
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == ";" and depth == 0 and text[i + 1:i + 2] == " ":
            parts.append(text[start:i + 1].strip())
            start = i + 2
    parts.append(text[start:].strip())
    parts = [p for p in parts if p]
    return parts if len(parts) >= 2 and all(len(p) >= 12 for p in parts) else []


HEADER = """# WEB_TRACE: requirement ledger for WEB_ACCESS_SPEC.md

One row per requirement of the spec, in the spec's own words. This file is how you prove you did EVERYTHING it asks.

HOW TO USE
- Each row starts with a status line: `[ID] Wn STATUS: TODO | EVIDENCE: -`. `Wn` is the phase by which the row must be DONE.
- The ONLY thing you may edit is a status line (and nothing else in this file). The `REQ` and `CLAUSES` lines are locked by
  tests/test_web_trace.py: any change to them fails the suite. Do not delete, reword, merge, reorder or add rows.
- To finish a row, replace its status line with (this is the whole line):
  `[ID] Wn STATUS: DONE | EVIDENCE: impl=path::symbol; test=tests/test_x.py::test_name`
  Evidence tokens, separated by `; `:
    impl=<file>::<symbol>      a def/class/constant you wrote (the file and the symbol must exist)
    test=<tests/file>::<name>  a test function that exists and really asserts something
    doc=<file>#<text>          the file exists and contains that text (README / WEB_PROGRESS.md rows)
    note=<one sentence>        why this evidence covers the row (required on `proc` rows)
    gate=Wn                    for PHS rows only: the phase gate passed
- Row kinds: `code` needs impl+test. `doc` needs doc. `proc` needs note plus one of impl/test/doc. `gate` needs gate.
- A row with CLAUSES needs a test per clause (a), (b), ... Cite every test name in the evidence.
- Allowed statuses: TODO, DONE, BLOCKED. `BLOCKED` needs `EVIDENCE: reason=<why>` and an `ask_user` call. Never write PARTIAL,
  SKIPPED, N/A or DEFERRED: a row is either DONE with real evidence or it is not done.
- Evidence is checked mechanically (files, symbols and tests must exist). Never write evidence from memory: grep first.

ROWS
"""


def spec_map(spec_text: str) -> str:
    heads = [(i, ln) for i, ln in enumerate(spec_text.split("\n"), 1) if ln.startswith("#")]
    total = len(spec_text.split("\n"))
    lines = ["SPEC MAP (read_file WEB_ACCESS_SPEC.md with start/end; at most 120 lines per call):"]
    for k, (i, ln) in enumerate(heads):
        end = heads[k + 1][0] - 1 if k + 1 < len(heads) else total
        lines.append(f"  lines {i}-{end}: {ln.lstrip('# ').strip()[:70]}")
    return "\n".join(lines) + "\n\n"


def render(rows: list[dict], status: dict | None = None, spec_text: str = "") -> str:
    out = [HEADER.replace("ROWS\n", spec_map(spec_text) + "ROWS\n") if spec_text else HEADER]
    for r in rows:
        st = (status or {}).get(r["id"], ("TODO", "-"))
        out.append(f"[{r['id']}] {r['due']} STATUS: {st[0]} | EVIDENCE: {st[1]}")
        out.append(f"  REQ ({r['kind']}, spec §{r['sec']}): {r['text']}")
        cl = clauses(r["text"]) if r["kind"] == "code" else []
        if cl:
            out.append("  CLAUSES: " + " ".join(f"({chr(97 + i)}) {c}" for i, c in enumerate(cl)))
        out.append("")
    return "\n".join(out)


ROW_RX = re.compile(r"^\[(?P<id>[A-Z]+-\d+)\] (?P<due>W\d) STATUS: (?P<status>\w+) \| EVIDENCE: (?P<ev>.*)$")
REQ_RX = re.compile(r"^  REQ \((?P<kind>\w+), spec §(?P<sec>[^)]*)\): (?P<text>.*)$")


def parse_ledger(text: str) -> list[dict]:
    rows, cur = [], None
    for ln in text.split("\n"):
        m = ROW_RX.match(ln)
        if m:
            cur = {**m.groupdict(), "req": "", "kind": "", "clauses": "", "line": ln}
            rows.append(cur)
            continue
        if cur is None:
            continue
        m = REQ_RX.match(ln)
        if m:
            cur["kind"], cur["req"] = m.group("kind"), m.group("text")
        elif ln.startswith("  CLAUSES: "):
            cur["clauses"] = ln
    return rows


def protected_hashes(root: Path = ROOT) -> dict:
    files = list(PROTECTED) + sorted(p.relative_to(root).as_posix() for d in ("nsoh/verify", "nsoh/patching")
                                      for p in (root / d).glob("*.py"))
    return {f: sha_file(root / f) for f in files if (root / f).exists()}


def constants(rows: list[dict], root: Path = ROOT) -> str:
    version = re.search(r'__version__ = "([^"]+)"', (root / "nsoh/__init__.py").read_text()).group(1)
    body = "\n".join(f"{r['id']}\t{r['due']}\t{r['kind']}\t{r['text']}" for r in rows)
    lines = ["# BEGIN GENERATED (python scripts/webtrace.py --write)",
             f'SPEC_SHA256 = "{sha_file(SPEC)}"',
             f'TOOLING_SHA256 = "{sha_file(Path(__file__))}"',
             f'PROTOCOL_SHA256 = "{sha_file(ROOT / "WEB_EXEC_PROTOCOL.md")}"',
             f"ROW_COUNT = {len(rows)}",
             f'REQ_SHA256 = "{sha(body)}"',
             f'BASELINE_VERSION = "{version}"',
             "PROTECTED = {"] + [f'    "{k}": "{v}",' for k, v in protected_hashes(root).items()] + ["}", "# END GENERATED"]
    return "\n".join(lines)


def write(reset: bool = False) -> None:
    rows = build_rows(SPEC.read_text(encoding="utf-8"))
    old = {r["id"]: r for r in parse_ledger(LEDGER.read_text(encoding="utf-8"))} if LEDGER.exists() and not reset else {}
    status = {i: (o["status"], o["ev"]) for i, o in old.items() if i in {r["id"] for r in rows}
              and norm(o["req"]) == norm(next(r["text"] for r in rows if r["id"] == i))}
    LEDGER.write_text(render(rows, status, SPEC.read_text(encoding="utf-8")), encoding="utf-8")
    t = TESTFILE.read_text(encoding="utf-8")
    t = re.sub(r"# BEGIN GENERATED.*?# END GENERATED", lambda _: constants(rows), t, flags=re.DOTALL)
    TESTFILE.write_text(t, encoding="utf-8")
    print(f"{len(rows)} rows; kept status of {len(status)}")


def status() -> None:
    rows = parse_ledger(LEDGER.read_text(encoding="utf-8"))
    for ph in PHASES:
        mine = [r for r in rows if r["due"] == ph]
        done = sum(r["status"] == "DONE" for r in mine)
        print(f"{ph}: {done}/{len(mine)} DONE" + ("" if done == len(mine) else "   open: " + ", ".join(r["id"] for r in mine if r["status"] != "DONE")))
    print(f"TOTAL: {sum(r['status'] == 'DONE' for r in rows)}/{len(rows)} DONE")


if __name__ == "__main__":
    if "--status" in sys.argv:
        status()
    elif "--write" in sys.argv or "--reset" in sys.argv:
        write(reset="--reset" in sys.argv)
    else:
        print(__doc__)
