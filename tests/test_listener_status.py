"""Runtime health must reflect the audio stream, even with wake enabled."""
import contextlib
import io
import json
import os
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import logstate as state, wake

state.WAKEWORD_ENABLED = True
state.RECORD_TARGET = "test"
state.DAEMON_LOCK_PATH = Path("pid")
state.DAEMON_LOCK_PATH.write_text(str(os.getpid()))
state._daemon_running = lambda: True


def status(verbose=False):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        if verbose:
            state._status_main(verbose=True)
        else:
            state._status_main()
    return out.getvalue()


state._write_state(state="running", pid=os.getpid())
with patch.dict(sys.modules, sherpa_onnx=None):
    wake._wake_listen(None, threading.Event())
assert "failed" in status(), status()
assert "shipboard[wake]" in status()
state._write_state(state="recording", trigger="wake", started=10., generation=1)
proc = MagicMock()
daemon = MagicMock()
daemon.view.generation = 1
daemon.view.wake_started = 10.
np = MagicMock()
np.sqrt.return_value = .1


def frames(_):
    if not getattr(frames, "started", False):
        frames.started = True
        return b"\0\0"
    report = status(True)
    assert "listening" in report and "quiet timer reset" in report, report
    assert "recording: wake" in report
    return b""


proc.stdout.read.side_effect = frames
with (patch.dict(sys.modules, numpy=np, sherpa_onnx=MagicMock()),
      patch.object(wake, "_ensure_sherpa_model", return_value=True),
      patch.object(wake, "_ensure_sherpa_keywords", return_value=True),
      patch.object(wake, "_SherpaKws"), patch.object(wake, "_notify"),
      patch.object(wake, "read_frame", lambda pipe, size, active: pipe.read(size)),
      patch.object(wake.subprocess, "Popen", return_value=proc),
      patch.object(wake.time, "monotonic", return_value=11.)):
    wake._wake_listen(daemon, threading.Event())
assert "audio stream ended" in status()
proc.terminate.assert_called_once()
daemon.requests.put.assert_not_called()
with patch.object(state.time, "monotonic", return_value=12.):
    state._write_state(listener="listening", read=12.)
    state._write_state(listener="listening", read=12.1)
    assert json.loads(state.STATE_PATH.read_text())["read"] == 12.
    state._write_state(state="copied", text="private")
    state._write_state(meter={"sample": 12.}, gen=1)
    assert "private" not in state.STATE_PATH.read_text()
    assert "meter" not in json.loads(state.STATE_PATH.read_text())
    assert "listening" in status()
    state.DAEMON_LOCK_PATH.write_text("0")
    assert "listening" not in status()
state.DAEMON_LOCK_PATH.write_text(str(os.getpid()))
with patch.object(state.time, "monotonic", return_value=16.):
    assert "stale" in status()
state.STATE_PATH.write_text('{"state":"running","text":"private"}')
assert "private" not in status(True)
