import textwrap

import pytest

FILES = {
    "pkg/__init__.py": "from .core import add, Calculator\n",
    "pkg/core.py": '''
        def add(a, b):
            """Add two numbers."""
            return a - b


        class Calculator:
            """Sums lists."""

            def total(self, xs):
                t = 0
                for x in xs:
                    t = add(t, x)
                return t

            def mean(self, xs):
                return self.total(xs) / len(xs)
    ''',
    "pkg/util.py": '''
        from .core import add


        def double(x):
            return add(x, x)
    ''',
    "pkg/old.py": '''
        def add(a, b):
            return a + b
    ''',
    "tests/test_core.py": '''
        from pkg import add, Calculator


        def test_add():
            assert add(2, 3) == 5


        def test_total():
            assert Calculator().total([1, 2, 3]) == 6


        def test_mean():
            assert Calculator().mean([2, 4]) == 3
    ''',
}


@pytest.fixture
def toy(tmp_path):
    for rel, body in FILES.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(body).lstrip("\n"))
    (tmp_path / ".nsoh").mkdir()
    return tmp_path


GOOD_EDIT = {"analysis": "add subtracts", "confidence": 0.9, "edits": [
    {"file": "pkg/core.py", "search": "    return a - b", "replace": "    return a + b"}]}
SYNTAX_EDIT = {"analysis": "x", "confidence": 0.3, "edits": [
    {"file": "pkg/core.py", "search": "    return a - b", "replace": "    return a +"}]}
WRONG_EDIT = {"analysis": "x", "confidence": 0.5, "edits": [
    {"file": "pkg/core.py", "search": "    return a - b", "replace": "    return a * b"}]}


@pytest.fixture(autouse=True)
def _isolated_user_config(tmp_path_factory, monkeypatch):
    """Per-user nsoh config (permission rules, trusted model URLs) goes to a temp dir, never the real ~/.config."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg-config")))
