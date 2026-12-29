"""pytest entry point for the standalone check scripts in this directory.

Each standalone script runs its checks at import time and exits non-zero on
failure, so they are executed one per subprocess here. The child gets a
throwaway HOME / XDG dirs so no test reads or writes the developer's real
shipboard config, state or lock files.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import collect_ignore

HERE = Path(__file__).resolve().parent
SCRIPTS = sorted(HERE / name for name in collect_ignore)


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_script(script, tmp_path):
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("SHIPBOARD_", "WHISPER_"))
    }
    env.update(
        HOME=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        XDG_RUNTIME_DIR=str(tmp_path / "run"),
        PYTHONDONTWRITEBYTECODE="1",
    )
    proc = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True, text=True, env=env, timeout=300, cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
