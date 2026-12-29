"""CLI logging checks without starting a real microphone listener."""
import io
import select
import subprocess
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
        assert kwargs["stdout"] == subprocess.DEVNULL
        assert args[0][-1] == f"--log={path}"
        with patch.object(cli, "_daemon_main", lambda: print("detached") or 0):
            assert run(args[0][-1]) == 0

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


def test_foreground_rotation(tmp_path):
    path = tmp_path / "voice.log"
    path.touch(mode=0o644)
    out, err = io.StringIO(), io.StringIO()
    with patch.object(cli, "_LOG_BYTES", 12), patch.object(cli, "_daemon_main", foreground), \
            redirect_stdout(out), redirect_stderr(err):
        for _ in range(4):
            assert run("--log", str(path)) == 0
    assert out.getvalue() == "mic level\n" * 4
    assert err.getvalue().count("diagnostic") == 4
    assert len(list(tmp_path.iterdir())) == 4
    for i, expected in enumerate(["diagnostic\n", "mic level\n"] * 2):
        log = Path(f"{path}.{i}") if i else path
        assert log.read_text() == expected
        assert log.stat().st_mode & 0o777 == 0o600


def test_detached_rotation_and_follow(tmp_path):
    path = tmp_path / "voice log"
    path.write_text("before\n")
    popen = subprocess.Popen
    children = []

    def spawn(command, **kwargs):
        # Replace only the real microphone entry point in a detached interpreter.
        code = f"""
import sys
sys.path.insert(0, {str(Path(cli.__file__).resolve().parents[1])!r})
from shipboard import cli
cli._LOG_BYTES = 11
def fake_daemon():
    print('after', file=sys.stderr)
    print('done')
    return 0
cli._daemon_main = fake_daemon
raise SystemExit(cli.main())
"""
        children.append(popen([*command[:3], "-c", code, *command[5:]], **kwargs))
        return children[-1]

    def follow(command):
        with popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as reader:
            try:
                assert select.select([reader.stdout], [], [], 5)[0]
                assert reader.stdout.readline() == b"before\n"
                with patch.object(cli, "_daemon_pids", return_value=[]), \
                        patch.object(cli.subprocess, "Popen", spawn):
                    assert run("start", "--log", str(path)) == 0
                assert children[0].wait(timeout=5) == 0
                assert select.select([reader.stdout], [], [], 10)[0]
                assert reader.stdout.readline() == b"after\n"
                assert path.read_text() == "after\ndone\n"
            finally:
                reader.terminate()
        return subprocess.CompletedProcess(command, 0)

    with patch.object(cli.subprocess, "run", follow):
        assert run("logs", "-f", str(path)) == 0
    assert Path(f"{path}.1").read_text() == "before\n"


def test_long_unicode_write(tmp_path):
    path = tmp_path / "voice.log"
    with patch.object(cli, "_LOG_BYTES", 9), cli._open_log(path, None) as log:
        log.write("🎤" * 7)
    logs = [Path(f"{path}.{i}") for i in (3, 2, 1)] + [path]
    assert all(log.stat().st_size <= 9 for log in logs)
    assert "".join(log.read_text() for log in logs) == "🎤" * 7


def test_detached_logging_defaults(tmp_path):
    path = tmp_path / "daemon.log"
    with patch.object(cli, "DEFAULT_LOG", path), \
            patch.object(cli, "_daemon_pids", return_value=[]), \
            patch.object(cli, "_daemon_running", return_value=False), \
            patch.object(cli.subprocess, "run") as systemctl, \
            patch.object(cli.subprocess, "Popen") as spawn:
        systemctl.return_value.returncode = 3
        for command in ("start", "daemon", "restart"):
            assert run(command) == 0
            assert spawn.call_args.args[0][-1] == f"--log={path}"
            assert run(command, "--no-log") == 0
            assert spawn.call_args.args[0][-1] == "shipboard"
        systemctl.return_value.returncode = 0
        spawn.reset_mock()
        assert run("restart") == 0
        spawn.assert_not_called()


def test_follow_warns_about_inactive_file(tmp_path):
    path = tmp_path / "old.log"
    path.touch()
    with patch.object(cli, "_daemon_running", return_value=True), \
            patch.object(cli, "_current_state") as state, \
            patch.object(cli.subprocess, "run") as tail:
        tail.return_value.returncode = 0
        for active, warning in [(None, "disabled"), ("/other.log", "/other.log"), (str(path), "")]:
            state.return_value = {"log_path": active}
            with redirect_stderr(io.StringIO()) as errors:
                assert run("logs", "-f", str(path)) == 0
            err = errors.getvalue()
            assert (warning in err) if warning else not err


if __name__ == "__main__":
    for check in (test_foreground_rotation, test_detached_rotation_and_follow, test_long_unicode_write,
                  test_detached_logging_defaults, test_follow_warns_about_inactive_file):
        with tempfile.TemporaryDirectory() as directory:
            check(Path(directory))
