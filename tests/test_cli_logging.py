"""CLI logging checks without starting a real microphone listener."""
import io
import sys
import tempfile
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import cli


def run(*args):
    with patch.object(sys, "argv", ["shipboard", *args]):
        return cli.main()


def foreground():
    print("mic level")
    print("diagnostic", file=sys.stderr)
    return 0


with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "state" / "daemon.log"
    out, err = io.StringIO(), io.StringIO()
    with patch.object(cli, "DEFAULT_LOG", path), patch.object(cli, "_daemon_main", foreground):
        with redirect_stdout(out), redirect_stderr(err):
            assert run("--log") == 0
            assert run("--log-file", str(path)) == 0
        assert out.getvalue() == "mic level\n" * 2
        assert err.getvalue().count("diagnostic") == 2
        assert path.read_text() == "mic level\ndiagnostic\n" * 2
        assert path.stat().st_mode & 0o077 == 0
        with patch.object(cli.subprocess, "run") as tail:
            tail.return_value.returncode = 0
            assert run("logs", "-f") == 0
            assert tail.call_args.args[0] == ["tail", "-n", "50", "-F", "--", str(path)]

    def spawn(*args, **kwargs):
        assert kwargs["stderr"] == cli.subprocess.STDOUT
        kwargs["stdout"].write("detached\n")

    with patch.object(cli, "_daemon_pids", return_value=[]), \
            patch.object(cli, "_daemon_running", return_value=False), \
            patch.object(cli.subprocess, "run") as systemctl, \
            patch.object(cli.subprocess, "Popen", spawn):
        systemctl.return_value.returncode = 3
        for command in ("start", "daemon", "restart"):
            assert run(command, "--log", str(path)) == 0
        assert path.read_text().count("detached") == 3
        systemctl.return_value.returncode = 0
        try:
            run("restart", "--log", str(path))
        except SystemExit as exc:
            assert "journalctl" in str(exc)
        else:
            raise AssertionError("must not replace a managed daemon")
