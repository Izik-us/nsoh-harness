"""input() in notebooks must work under a REAL ipykernel, not just when the bootstrap is exec'd in-process.

ipykernel re-installs kernel.raw_input as builtins.input before every cell, so patching builtins.input once in a
bootstrap cell is silently undone. The earlier mocked test could not see that; these tests start a real kernel."""
import importlib.util
import json

import pytest

from nsoh.adapters.notebook import execute_notebook

needs_kernel = pytest.mark.skipif(
    not all(importlib.util.find_spec(m) for m in ("nbconvert", "ipykernel", "jupyter_client")),
    reason="needs nbconvert + ipykernel")


def _kernel_available() -> bool:
    try:
        from jupyter_client.kernelspec import find_kernel_specs
        return "python3" in find_kernel_specs()
    except Exception:
        return False


def _write(tmp_path, *sources):
    nb = {"nbformat": 4, "nbformat_minor": 5,
          "metadata": {"kernelspec": {"name": "python3", "display_name": "Python 3", "language": "python"}},
          "cells": [{"cell_type": "code", "id": f"c{i}", "metadata": {}, "execution_count": None, "outputs": [], "source": s}
                    for i, s in enumerate(sources)]}
    path = tmp_path / "temp.ipynb"
    path.write_text(json.dumps(nb), encoding="utf-8")
    return path


def _stdout(result) -> str:
    data = result.data if isinstance(result.data, str) else result.data.decode("utf-8")
    return "".join("".join(o.get("text", [])) if isinstance(o.get("text"), list) else o.get("text", "")
                   for c in json.loads(data)["cells"] for o in c.get("outputs", []) if o.get("output_type") == "stream")


@needs_kernel
@pytest.mark.skipif(not _kernel_available(), reason="python3 kernelspec not installed")
@pytest.mark.parametrize("value,expected", [("310", "hot"), ("295", "moderate"), ("250", "cold")])
def test_input_is_answered_in_a_real_kernel(tmp_path, value, expected):
    nb = _write(tmp_path, 'temp = int(input("what is the temp currently? "))\n'
                          'print("hot" if temp > 303 else "cold" if temp < 288 else "moderate")\n')
    res = execute_notebook(nb, tmp_path, 120, input_values=[value])
    assert res.ok, res.diagnostics
    assert expected in _stdout(res) and "StdinNotImplementedError" not in (res.output or "")


@needs_kernel
@pytest.mark.skipif(not _kernel_available(), reason="python3 kernelspec not installed")
def test_inputs_are_consumed_in_order_across_cells(tmp_path):
    nb = _write(tmp_path, 'a = input("a? ")', 'b = input("b? ")', 'print(a + "-" + b)')
    res = execute_notebook(nb, tmp_path, 120, input_values=["x", "y"])
    assert res.ok, res.diagnostics
    assert "x-y" in _stdout(res)


@needs_kernel
@pytest.mark.skipif(not _kernel_available(), reason="python3 kernelspec not installed")
def test_missing_input_values_is_a_clear_not_run_without_ansi(tmp_path):
    nb = _write(tmp_path, 'input("name? ")')
    res = execute_notebook(nb, tmp_path, 120, input_values=[])
    assert not res.ok and res.output.startswith("NOT RUN") and "input_values" in " ".join(res.diagnostics)
    assert "\x1b[" not in " ".join(res.diagnostics)


def test_bootstrap_hooks_the_kernel_raw_input_not_just_builtins():
    from nsoh.adapters.notebook import _notebook_input_bootstrap
    code = _notebook_input_bootstrap(["1"])
    assert "kernel.raw_input" in code and "pre_run_cell" in code
    ns: dict = {}
    exec(code, ns)                                    # still harmless outside a kernel (no get_ipython)
    import builtins
    original = builtins.input
    try:
        assert builtins.input("p? ") == "1"
    finally:
        builtins.input = original


@needs_kernel
@pytest.mark.skipif(not _kernel_available(), reason="python3 kernelspec not installed")
def test_live_kernel_input_is_brokered_across_cells(tmp_path):
    nb = _write(tmp_path,
                'product = input("Product name? ")\nprint("PRODUCT=" + product)',
                'version = input("Version? ")\nprint("RESULT=" + product + ":" + version)')
    prompts = []

    def answer(prompt, secret=False):
        prompts.append((prompt, secret))
        return "CHIMERA" if len(prompts) == 1 else "Mk5"

    res = execute_notebook(nb, tmp_path, 120, input_handler=answer)
    assert res.ok, (res.diagnostics, res.output)
    assert prompts == [("Product name? ", False), ("Version? ", False)]
    stream = _stdout(type("Result", (), {"data": res.data})())
    assert "PRODUCT=CHIMERA" in stream
    assert "RESULT=CHIMERA:Mk5" in stream
    original = json.loads(nb.read_text(encoding="utf-8"))
    assert all(not cell.get("outputs") for cell in original["cells"])


@needs_kernel
@pytest.mark.skipif(not _kernel_available(), reason="python3 kernelspec not installed")
def test_live_kernel_password_input_is_marked_secret(tmp_path):
    nb = _write(tmp_path,
                'import getpass\nsecret = getpass.getpass("Password: ")\nprint("received")')
    prompts = []
    res = execute_notebook(nb, tmp_path, 120,
                           input_handler=lambda prompt, secret=False: prompts.append((prompt, secret)) or "top-secret")
    assert res.ok, (res.diagnostics, res.output)
    assert prompts == [("Password: ", True)]
    assert "top-secret" not in _stdout(type("Result", (), {"data": res.data})())
