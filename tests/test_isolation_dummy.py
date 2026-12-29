import os
import subprocess
import sys

import pytest

from nsoh.utilities.isolation import dummy_capability, wrap_command


@pytest.mark.skipif(os.name != "nt", reason="dummy backend is a Windows test fixture")
def test_windows_dummy_backend_wraps_a_command(tmp_path):
    cap = dummy_capability()
    command = subprocess.list2cmdline([
        sys.executable,
        "-c",
        "import os; print(os.environ.get('NSOH_DUMMY_ISOLATION'))",
    ])

    argv, isolated = wrap_command(command, tmp_path, backend=cap)
    result = subprocess.run(
        argv,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )

    assert cap.mode == "dummy"
    assert cap.available
    assert isolated
    assert result.stdout.strip() == "1"
