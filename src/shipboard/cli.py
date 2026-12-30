"""Entry points: subcommand dispatch, daemon lifecycle, one-shot helpers."""

from __future__ import annotations

import argparse
from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
import fcntl
import json
import os
import signal
import stat
import subprocess
import threading
import sys
import time
from pathlib import Path

from .actions import _notify, copy_to_clipboard, normalize_text, send_keys
from .backend import backend_main
from .config import (DAEMON_LOCK_PATH, LOCK_PATH, SCROLL_SEND_ENTER,
                     SHOW_TRANSCRIPT)
from .daemon import _Daemon, _hotkey_warning, _watch_devices, run_record_cycle
from .failed import list_failed
from .locks import manual_paste, open_lock
from .logstate import STATE_PATH, _current_state, _daemon_running, _status_main
from .setup_tui import _config_main, _setup_main, _tui_main
from .stt import (segments_to_timestamped_text, transcribe, transcribe_segments)

def _daemon_pids() -> list[int]:
    """PIDs of the running daemon.

    The daemon holds an exclusive flock on DAEMON_LOCK_PATH and records its pid
    there, so the lock — not a guess from process argv — says whether one is
    running and which process it is. (Matching argv shapes found the whisper
    proxy instead of the daemon and missed a pipx-launched daemon.)
    """
    if not _daemon_running():
        return []
    try:
        pid = int(Path(DAEMON_LOCK_PATH).read_text().strip())
    except (OSError, ValueError):
        return []
    if pid == os.getpid() or not Path(f"/proc/{pid}").exists():
        return []
    return [pid]


DEFAULT_LOG = STATE_PATH.with_name("daemon.log")
_LOG_BYTES = 5 * 1024 * 1024
_LOG_BACKUPS = 3


class _RotatingLog:
    """One byte budget shared by the daemon's stdout and stderr writers."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.stream = self._open()

    def _open(self):
        fd = os.open(self.path, os.O_APPEND | os.O_CREAT | os.O_WRONLY |
                     os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("expected a regular log file")
            os.fchmod(fd, 0o600)
            return os.fdopen(fd, "ab", buffering=0)
        except Exception:
            os.close(fd)
            raise

    def _rotate(self):
        for index in range(_LOG_BACKUPS, 0, -1):
            source = self.path if index == 1 else Path(f"{self.path}.{index - 1}")
            try:
                source.replace(f"{self.path}.{index}")
            except FileNotFoundError:
                continue
        new = self._open()
        self.stream.close()
        self.stream = new

    def write(self, text):
        data = memoryview(text.encode("utf-8", errors="backslashreplace"))
        with self.lock:
            while data:
                room = _LOG_BYTES - self.stream.tell()
                if len(data) > room and room < _LOG_BYTES:
                    self._rotate()
                    room = _LOG_BYTES
                # Keep even a very long diagnostic within the byte limit.
                end = min(room, len(data))
                while end < len(data) and data[end] & 0xC0 == 0x80:
                    end -= 1
                if not end:
                    raise ValueError("log limit too small for a UTF-8 character")
                data = data[self.stream.write(data[:end]):]

    def flush(self):
        with self.lock:
            self.stream.flush()

    def close(self):
        self.stream.close()


def _add_log_option(parser):
    parser.add_argument("--log", "--log-file", nargs="?", type=Path,
                        const=DEFAULT_LOG, metavar="PATH",
                        help=f"append daemon output to PATH (default {DEFAULT_LOG})")


def _open_log(path, parser):
    if path is None:
        return nullcontext()
    path = path.expanduser()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stream = _RotatingLog(path)
    except OSError as exc:
        parser.error(f"cannot open log: {exc}")
    print(f"shipboard: log file {path}", file=sys.stderr)
    return closing(stream)


class _Tee:
    def __init__(self, console, logfile):
        self.console = console
        self.logfile = logfile
        self.shipboard_log_path = str(logfile.path.absolute())

    def __getattr__(self, name):
        return getattr(self.console, name)

    def write(self, text):
        self.logfile.write(text)
        return self.console.write(text)

    def flush(self):
        self.logfile.flush()
        self.console.flush()


def _logs_main(argv):
    parser = argparse.ArgumentParser(prog="shipboard logs")
    parser.add_argument("-f", "--follow", action="store_true")
    parser.add_argument("path", nargs="?", type=Path, default=DEFAULT_LOG)
    args = parser.parse_args(argv)
    path = args.path.expanduser()
    st = _current_state(_daemon_running())
    if st.get("log_path") is None and "log_path" in st:
        print("shipboard: file logging disabled. Enable with shipboard restart --log", file=sys.stderr)
    elif st.get("log_path") and Path(st["log_path"]).resolve() != path.resolve():
        print(f"shipboard: daemon is logging to {st['log_path']}", file=sys.stderr)
    if not path.is_file():
        parser.error(f"no log at {path}. Start logging with shipboard restart --log")
    try:
        return subprocess.run(["tail", "-n", "50", *(["-F"] if args.follow else []),
                               "--", str(path)]).returncode
    except KeyboardInterrupt:
        return 0


def _spawn_daemon(logfile):
    # The child owns rotation. An inherited file descriptor would keep
    # writing to the original inode after renaming the log.
    command = [sys.executable, "-u", "-P", "-m", "shipboard"]
    if logfile:
        command.append(f"--log={logfile.path}")
    subprocess.Popen(
        command,
        start_new_session=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
    )


def _restart_daemon(logfile=None, *, no_log=False) -> str:
    try:
        action = "is-active" if logfile else "restart"
        r = subprocess.run(
            ["systemctl", "--user", action, "shipboard"],
            capture_output=True, timeout=15,
        )
        if r.returncode == 0:
            if logfile:
                raise SystemExit("shipboard: systemd manages this daemon. "
                                 "View logs with journalctl --user -u shipboard -f")
            return "restarted via systemd"
    except (OSError, subprocess.TimeoutExpired):
        pass
    # Validate the default destination before interrupting the old daemon.
    # An explicit file is already open in the CLI caller.
    if logfile is None and not no_log:
        with _open_log(DEFAULT_LOG, argparse.ArgumentParser(prog="shipboard restart")) as default:
            return _replace_detached(default)
    return _replace_detached(logfile)


def _replace_detached(logfile):
    for pid in _daemon_pids():
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + 6
    while _daemon_running():
        if time.monotonic() >= deadline:
            raise SystemExit("shipboard: old daemon still running")
        time.sleep(0.05)
    _spawn_daemon(logfile)
    return "restarted (detached)"


def _daemon_main() -> int:
    lock_fh = open_lock(DAEMON_LOCK_PATH)
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("shipboard: daemon already running", file=sys.stderr)
        return 0
    # Record our pid for stop/restart (we hold the flock, so this is ours).
    lock_fh.seek(0)
    lock_fh.truncate()
    lock_fh.write(f"{os.getpid()}\n")
    lock_fh.flush()
    daemon = _Daemon()

    def _terminate(signum, _frame):
        # Never unwind midway through acquiring or transferring a recorder.
        daemon.exit_requested = True

    signal.signal(signal.SIGINT, _terminate)
    signal.signal(signal.SIGTERM, _terminate)
    try:
        daemon.run()
    except KeyboardInterrupt:
        pass
    finally:
        # Ignore further signals so a second SIGTERM can't abort the cleanup.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        daemon.shutdown()
        lock_fh.close()
    return 0


def _report_hotkeys() -> None:
    """Detached children cannot write to our terminal. Probe with the same config."""
    from .config import KEY_BINDINGS

    if not any(b.get("key") for b in KEY_BINDINGS):
        return
    try:
        devices = _watch_devices()
        if not devices:
            print(f"shipboard: {_hotkey_warning()}", file=sys.stderr)
        for device in devices:
            device.close()
    except (ImportError, OSError, SystemExit) as exc:
        print(f"shipboard: cannot check hotkeys: {exc}", file=sys.stderr)


def _start_daemon(logfile=None) -> int:
    """Start the daemon detached; alias for the `daemon`/`start` subcommands."""
    if _daemon_pids():
        print("shipboard: daemon already running", file=sys.stderr)
        _report_hotkeys()
        return 0
    _spawn_daemon(logfile)
    print("shipboard: daemon started (detached)")
    _report_hotkeys()
    return 0


def _stop_daemon() -> int:
    """SIGTERM every daemon process (the `stop` subcommand)."""
    pids = _daemon_pids()
    if not pids:
        print("shipboard: no daemon running", file=sys.stderr)
        return 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    print(f"shipboard: stopped daemon ({len(pids)} process(es))")
    return 0


def _restart_main(logfile=None, *, no_log=False) -> int:
    """Restart the daemon (the `restart` subcommand)."""
    print(f"shipboard: {_restart_daemon(logfile, no_log=no_log)}")
    _report_hotkeys()
    return 0


def _send_main() -> int:
    """One-shot paste + Enter (manual/backup trigger, e.g. a WM bind)."""
    try:
        manual_paste(LOCK_PATH, send_keys, enter=SCROLL_SEND_ENTER)
    except BlockingIOError:
        _notify("shipboard", "Live or one-shot operation in progress — skipping paste")
        return 1
    except Exception as exc:
        _notify("shipboard", f"Failed to send: {exc}")
        return 1
    return 0


def _process_main(argv: list[str]) -> int:
    """Transcribe an already-recorded audio file (the `process` subcommand).

    Prints the transcript to stdout so it composes with shell redirection;
    `--copy` keeps the daemon's clipboard behaviour. Unlike `--file`, a
    failure is always reported: non-zero exit and a message on stderr.
    """
    parser = argparse.ArgumentParser(
        prog="shipboard process",
        description="Transcribe an already-recorded audio file.",
    )
    parser.add_argument("path", type=Path, help="audio file to transcribe")
    parser.add_argument(
        "--copy", action="store_true",
        help="copy the transcript to the clipboard instead of printing it",
    )
    parser.add_argument(
        "--timestamps", nargs="?", const="text", choices=("text", "json"),
        default=None,
        help="emit per-segment timings instead of a plain transcript: "
             "bare flag -> '[hh:mm:ss] text' lines, 'json' -> the raw segments "
             "array. Output always goes to stdout; --copy is not used",
    )
    args = parser.parse_args(argv)

    wav = args.path.expanduser().resolve()
    if not wav.is_file():
        print(f"shipboard: file not found: {wav}", file=sys.stderr)
        return 1

    # Same lock as the record path: never transcribe while a recording is in
    # flight, or the two would race for the clipboard.
    lock_fh = open_lock(LOCK_PATH)
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_fh.close()
        print("shipboard: recording in progress — retry when it finishes", file=sys.stderr)
        return 1
    try:
        _notify("shipboard", "Processing speech...")
        try:
            if args.timestamps:
                segments = transcribe_segments(wav)
                payload = (
                    json.dumps(segments, ensure_ascii=False, indent=2)
                    if args.timestamps == "json"
                    else segments_to_timestamped_text(segments)
                )
            else:
                text = normalize_text(transcribe(wav))
        except Exception as exc:
            _notify("shipboard", f"Recognition error: {exc}")
            print(f"shipboard: {exc}", file=sys.stderr)
            return 1
        if args.timestamps:
            if not payload.strip():
                _notify("shipboard", "Nothing recognized")
                print("shipboard: nothing recognized", file=sys.stderr)
                return 1
            print(payload)
            return 0
        if not text:
            _notify("shipboard", "Nothing recognized")
            print("shipboard: nothing recognized", file=sys.stderr)
            return 1
        if args.copy:
            try:
                copy_to_clipboard(text)
            except Exception as exc:
                print(f"shipboard: copy failed: {exc}", file=sys.stderr)
                return 1
            _notify("shipboard", "Copied: " + (
                text[:100] if SHOW_TRANSCRIPT else f"{len(text)} chars"))
        else:
            print(text)
        return 0
    finally:
        lock_fh.close()


def _retry_main(argv: list[str]) -> int:
    """Re-run transcription on a recording kept after an STT failure."""
    parser = argparse.ArgumentParser(
        prog="shipboard retry",
        description="Retry the newest recording kept after a failed "
                    "transcription (copies the result to the clipboard).",
    )
    parser.add_argument("--list", action="store_true",
                        help="list kept recordings, newest first, and exit")
    args = parser.parse_args(argv)
    kept = list_failed()
    if args.list:
        for path in reversed(kept):
            print(path)
        return 0
    if not kept:
        print("shipboard: no failed recordings to retry", file=sys.stderr)
        return 1
    newest = kept[-1]
    rc = _process_main([str(newest), "--copy"])
    if rc == 0:
        newest.unlink(missing_ok=True)
    return rc


def main() -> int:
    if sys.argv[1:2] == ["doctor"]:
        from .doctor import doctor_main
        argparse.ArgumentParser(prog="shipboard doctor",
                                description="Check the installation without recording or waking Whisper.").parse_args(sys.argv[2:])
        return doctor_main()
    if sys.argv[1:2] == ["status"]:
        parser = argparse.ArgumentParser(prog="shipboard status")
        parser.add_argument("--verbose", "-v", action="store_true")
        return _status_main(verbose=parser.parse_args(sys.argv[2:]).verbose)
    if sys.argv[1:2] == ["config"]:
        return _config_main()
    if sys.argv[1:2] == ["setup"]:
        # Default setup is the full-screen TUI when run interactively.
        # `shipboard setup --cli` (or a non-tty stdin) falls back to the
        # numbered dialog.
        if "--cli" in sys.argv[2:] or not sys.stdin.isatty() or os.environ.get("TERM") == "dumb":
            return _setup_main()
        return _tui_main()
    if sys.argv[1:2] in (["tui"], ["setup-tui"]):
        return _tui_main()
    if sys.argv[1:2] == ["logs"]:
        return _logs_main(sys.argv[2:])
    if sys.argv[1:2] in (["daemon"], ["start"], ["restart"]):
        parser = argparse.ArgumentParser(prog=f"shipboard {sys.argv[1]}")
        group = parser.add_mutually_exclusive_group()
        _add_log_option(group)
        group.add_argument("--no-log", action="store_true",
                           help="disable default file logging for this detached run")
        args = parser.parse_args(sys.argv[2:])
        if sys.argv[1] != "restart" and args.log is None and not args.no_log:
            args.log = DEFAULT_LOG
        with _open_log(args.log, parser) as logfile:
            if sys.argv[1] == "restart":
                return _restart_main(logfile, no_log=args.no_log)
            return _start_daemon(logfile)
    if sys.argv[1:2] == ["stop"]:
        return _stop_daemon()
    if sys.argv[1:2] == ["live"]:
        from .live import live_main
        return live_main(sys.argv[2:])
    if sys.argv[1:2] == ["process"]:
        return _process_main(sys.argv[2:])
    if sys.argv[1:2] == ["retry"]:
        return _retry_main(sys.argv[2:])
    if sys.argv[1:2] == ["unload"]:
        return backend_main(["stop", *sys.argv[2:]])
    if sys.argv[1:2] == ["backend"]:
        return backend_main(sys.argv[2:])

    parser = argparse.ArgumentParser(
        description=(
            "shipboard: voice daemon (Pause/Scroll Lock) + helpers.\n"
            "CLI subcommands: daemon/start (run detached), stop (SIGTERM), "
            "restart (systemd or respawn), logs [-f] (view or follow), status (state), doctor (installation checks), "
            "live (stream playback to the clipboard), "
            "process PATH (transcribe a recorded file to stdout), "
            "retry (re-transcribe the last recording kept after an STT failure), "
            "unload (stop local Whisper), backend up|stop|status (whisper-local container + proxy unit), "
            "config (TOML editor), --send (paste+Enter).\n"
            "Interactive: setup (full-screen TUI, default when a terminal; "
            "--cli forces the numbered dialog), tui/setup-tui (curses setup)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--send", action="store_true",
        help="one-shot: paste clipboard + Enter (skips daemon)",
    )
    parser.add_argument(
        "--seconds", type=float, default=0.0,
        help="record for a fixed duration (one-shot, no daemon)",
    )
    parser.add_argument(
        "--file", type=Path, default=None,
        help="transcribe an existing audio file and copy it (one-shot)",
    )
    parser.add_argument(
        "--no-copy", action="store_true",
        help="print the transcript instead of copying",
    )
    parser.add_argument(
        "--timestamps", nargs="?", const="text", choices=("text", "json"),
        default=None,
        help="with --file, emit per-segment timings: bare flag -> "
             "'[hh:mm:ss] text' lines, 'json' -> the raw segments array. "
             "Implies printing to stdout instead of copying",
    )
    _add_log_option(parser)
    args = parser.parse_args()
    if args.log is not None:
        if args.send or args.file or args.seconds or args.no_copy or args.timestamps:
            parser.error("--log is for daemon runs only")
        with _open_log(args.log, parser) as logfile:
            with redirect_stdout(_Tee(sys.stdout, logfile)), redirect_stderr(_Tee(sys.stderr, logfile)):
                return _daemon_main()

    if args.send:
        return _send_main()

    if args.file is not None or args.seconds > 0 or args.no_copy:
        # Legacy one-shot record flow (no daemon).
        lock_fh = open_lock(LOCK_PATH)
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0
        try:
            if args.file is not None:
                wav = args.file.expanduser().resolve()
                if not wav.is_file():
                    print(f"File not found: {wav}", file=sys.stderr)
                    return 1
                _notify("shipboard", "Processing speech...")
                try:
                    if args.timestamps:
                        segments = transcribe_segments(wav)
                        payload = (
                            json.dumps(segments, ensure_ascii=False, indent=2)
                            if args.timestamps == "json"
                            else segments_to_timestamped_text(segments)
                        )
                    else:
                        text = normalize_text(transcribe(wav))
                except Exception as exc:
                    _notify("shipboard", f"Recognition error: {exc}")
                    return 1
                if args.timestamps:
                    if payload.strip():
                        print(payload)
                    return 0
                if args.no_copy:
                    print(text)
                else:
                    copy_to_clipboard(text)
                    _notify("shipboard", f"Copied: {text[:100]}")
                return 0
            return run_record_cycle(autosend=False, seconds=args.seconds)
        finally:
            lock_fh.close()

    return _daemon_main()


if __name__ == "__main__":
    raise SystemExit(main())
