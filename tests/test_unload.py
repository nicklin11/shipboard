"""Standalone CLI checks, run by test_suite.py."""
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import backend, cli

for args in (["unload"], ["backend", "stop"]):
    with patch.object(sys, "argv", ["shipboard", *args]), \
            patch.object(backend, "CONTAINER", "whisper-local"), \
            patch.object(Path, "is_file", return_value=True), \
            patch.object(backend, "_run", return_value=(0, "", "")) as run:
        assert cli.main() == 0
        run.assert_called_once_with(
            ["systemctl", "--system", "start", "whisper-guard-unload.service"], timeout=65)

for rc in (0, 1):
    with patch.object(backend, "CONTAINER", "custom"), \
            patch.object(backend, "_docker", return_value="docker"), \
            patch.object(backend, "_run", return_value=(rc, "", "denied")) as run:
        assert backend.backend_main(["stop"]) == rc
        run.assert_called_once_with(
            ["docker", "stop", "--timeout", "5", "--", "custom"], timeout=65)

# A TCP probe must close without writing even a health request.
with patch.object(backend.socket, "create_connection") as connect:
    assert backend._listening("http://localhost:10301/health")
    assert not connect.return_value.__enter__.return_value.method_calls

for blocked in (False, True):
    def guard_run(cmd, **kwargs):
        if cmd[0] == "systemctl":
            return 0, "active", ""
        if cmd == [str(backend.GUARD_CHECK), "--check"]:
            return int(blocked), "", "Strata model server running" if blocked else ""
        assert cmd == ["pgrep", "-x", "whisper-server"]
        return 1, "", ""

    with patch.object(backend, "CONTAINER", "whisper-local"), \
            patch.object(Path, "is_file", return_value=True), \
            patch.object(backend, "_run", guard_run), \
            patch.object(backend, "_listening", return_value=True):
        assert backend.backend_main(["status"]) == int(blocked)
