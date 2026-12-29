"""Safe Python parsing: refuse source whose syntax tree would be dangerously deep BEFORE handing it to ``ast.parse``.

Why: a pathological expression (``a+a+a+...`` x 50 000, ``-----...1`` x 200 000, ``x.y.y.y...``) produces a syntax
tree that is tens of thousands of levels deep. CPython turns that tree into Python objects with plain C recursion.
Depending on the version and platform that either raises ``RecursionError`` / ``MemoryError`` (which callers can catch)
or overflows the native stack and kills the whole process (Python 3.10 on Windows: "Windows fatal exception: stack
overflow"), which no ``try``/``except`` can recover from. Raising ``sys.setrecursionlimit`` would make it worse.

The guard tokenises the source (cheap, bounded work, no recursion) and estimates the tree depth that the parser would
build, from the things that add a level each: binary/unary operators, ternaries, ``not``/``await``/``lambda``,
attribute/call/subscript chains and bracket nesting. Real code stays far below the limit; generated or hostile input
is reported as a normal ``SyntaxError`` subclass, so every existing ``except SyntaxError`` handler already copes.
"""
from __future__ import annotations

import ast
import io
import tokenize

MAX_TREE_DEPTH = 400          # estimated levels; ordinary code needs a few dozen at most
BRACKET_WEIGHT = 4            # a nested bracket costs several grammar levels, not one
_MIN_SCAN_CHARS = 200         # a source shorter than this cannot reach the limit

_DEEPEN_OPS = frozenset({"+", "-", "*", "/", "//", "%", "@", "**", "<<", ">>", "&", "|", "^", "~", "."})
_DEEPEN_NAMES = frozenset({"not", "await", "if", "else"})
_OPENERS = frozenset({"(", "[", "{"})
_CLOSERS = frozenset({")", "]", "}"})
_RESET_OPS = frozenset({",", ":", "=", ";", "->", ":=", "+=", "-=", "*=", "/=", "//=", "%=", "@=", "&=", "|=", "^=",
                        ">>=", "<<=", "**="})


class SourceTooComplex(SyntaxError):
    """The syntax tree would be too deep to build safely."""


def tree_depth_estimate(src: str) -> tuple[int, int]:
    """(largest estimated tree depth, line where it was reached). Linear time, no recursion, never raises. Stops
    scanning as soon as the depth exceeds MAX_TREE_DEPTH, so the cost on hostile input is bounded too."""
    if len(src) < _MIN_SCAN_CHARS:
        return 0, 0
    ops = [0]            # per bracket level: operators / chain links seen since the last separator
    lam = [0]            # per bracket level: ``lambda`` keywords (they nest through ':' so are not reset by it)
    total = 0            # sum(ops) + sum(lam), kept incrementally
    best, best_line = 0, 0
    prev_kind = ""       # "name" | "close" | "other": what an opener directly after it would be (call/subscript)
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            kind, text = tok.type, tok.string
            if kind in (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING):
                continue
            if kind == tokenize.NEWLINE or kind == tokenize.ENDMARKER:
                ops, lam, total, prev_kind = [0], [0], 0, ""
                continue
            add = 0
            if kind == tokenize.OP:
                if text in _OPENERS:
                    if prev_kind in ("name", "close") and text in ("(", "["):
                        add = 1                                    # call / subscript extends the primary chain
                    if add:
                        ops[-1] += 1
                        total += 1
                    ops.append(0)
                    lam.append(0)
                    depth = total + BRACKET_WEIGHT * (len(ops) - 1)
                    if depth > best:
                        best, best_line = depth, tok.start[0]
                        if best > MAX_TREE_DEPTH:
                            break
                    prev_kind = "other"
                    continue
                if text in _CLOSERS:
                    if len(ops) > 1:
                        total -= ops.pop() + lam.pop()
                    prev_kind = "close"
                    continue
                if text in _RESET_OPS:
                    total -= ops[-1] + (lam[-1] if text == "," else 0)
                    ops[-1] = 0
                    if text == ",":
                        lam[-1] = 0
                    prev_kind = "other"
                    continue
                if text in _DEEPEN_OPS:
                    add = 1
                prev_kind = "other"
            elif kind == tokenize.NAME:
                if text == "lambda":
                    lam[-1] += 1
                    total += 1
                    prev_kind = "other"
                elif text in _DEEPEN_NAMES:
                    add = 1
                    prev_kind = "other"
                else:
                    prev_kind = "name"
            else:
                prev_kind = "name"                                 # numbers and strings can be called/subscripted too
            if add:
                ops[-1] += 1
                total += 1
            depth = total + BRACKET_WEIGHT * (len(ops) - 1)
            if depth > best:
                best, best_line = depth, tok.start[0]
                if best > MAX_TREE_DEPTH:
                    break    # verdict reached: do not spend time scanning the rest of a hostile file
    except (tokenize.TokenError, SyntaxError, ValueError, RecursionError, MemoryError):
        pass                 # malformed beyond this point: ast.parse reports it; what was scanned still counts
    return best, best_line


def _reason(depth: int, line: int, limit: int) -> str:
    return (f"source too complex to parse safely: expression nesting/chain of about {depth} levels near line {line} "
            f"(limit {limit}); split the expression")


def check_complexity(src: str, limit: int = MAX_TREE_DEPTH) -> str | None:
    """A human-readable reason when ``src`` is too deeply nested to parse safely, else None."""
    depth, line = tree_depth_estimate(src)
    return _reason(depth, line, limit) if depth > limit else None


def parse_python(src: str, filename: str = "<unknown>") -> ast.Module:
    """``ast.parse`` behind the complexity guard. Raises SourceTooComplex (a SyntaxError) for pathological input."""
    depth, line = tree_depth_estimate(src)
    if depth > MAX_TREE_DEPTH:
        raise SourceTooComplex(_reason(depth, line, MAX_TREE_DEPTH), (filename, line or 1, 1, None))
    return ast.parse(src, filename=filename)
