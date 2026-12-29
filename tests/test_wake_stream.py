"""Wake stream diagnostics are actionable, private and bounded."""
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import wake


def listen(reads, *, times=(), exit_code=1, detection=None, recording=False, action="record_send"):
    daemon = MagicMock()
    daemon.view.generation = 3
    daemon.view.busy = recording
    daemon.view.wake_started = 100. if recording else None
    proc = MagicMock()
    proc.stdout.read.side_effect = reads
    proc.poll.return_value = exit_code
    np = MagicMock()
    np.sqrt.return_value = .1
    detector = MagicMock()
    detector.describe.return_value = "private phrase"
    detector.feed.side_effect = detection
    detector.action_for.return_value = action
    with (patch.dict(sys.modules, numpy=np, sherpa_onnx=MagicMock()),
          patch.object(wake, "_ensure_sherpa_model", return_value=True),
          patch.object(wake, "_ensure_sherpa_keywords", return_value=True),
          patch.object(wake, "_SherpaKws", return_value=detector),
          patch.object(wake, "WAKEWORD_DEBUG", True),
          patch.object(wake, "_log") as log,
          patch.object(wake, "_write_state") as state,
          patch.object(wake, "read_frame", lambda pipe, size, active: pipe.read(size)),
          patch.object(wake.subprocess, "Popen", return_value=proc),
          patch.object(wake.time, "monotonic", side_effect=times)):
        wake._wake_listen(daemon, stop)
    proc.terminate.assert_called_once()
    assert "private" not in str(log.call_args_list) + str(state.call_args_list)
    return daemon, log.call_args_list, state.call_args.kwargs


stop = threading.Event()
for read, code, expected in [
    (b"", 7, "audio stream ended (exit 7)"),
    (b"", None, "audio stream ended (EOF)"),
    (OSError(5, "private device"), None, "audio read failed (OSError errno 5)"),
    (ValueError("private audio"), None, "audio read failed (ValueError)"),
]:
    _, logs, state = listen([read], exit_code=code)
    assert state["listener"] == "failed"
    reason = state["reason"]
    assert expected in reason and "PipeWire" in reason and "restart" in reason
    assert logs == [call(f"wakeword: {reason}")]

frame = b"\0\0"
daemon, logs, state = listen([frame] * 4 + [b""], times=[100, 100.1, 100.9, 101],
                             detection=["private phrase", None, None, None])
daemon.requests.put.assert_called_once_with(wake.WakeStart(3, True))
assert sum("wakeword: lvl" in item.args[0] for item in logs) == 2
assert sum("stream ended" in item.args[0] for item in logs) == 1

_, logs, state = listen([frame], times=[100], detection=ValueError("private"))
assert "listener crashed" in state["reason"]
assert "audio read failed" not in str(logs)


daemon, _, _ = listen([frame, b""], times=[101 + wake.MAX_HOLD], recording=True)
daemon.requests.put.assert_called_once_with(wake.Stop(3, "max_hold"))

with (patch.object(wake, "WAKEWORD_GRACE", 0),
      patch.object(wake, "WAKEWORD_STOP_SILENCE", .1),
      patch.object(wake, "_WAKE_SILENCE_RMS", .2)):
    daemon, _, _ = listen([frame, frame, b""], times=[101, 101.15], recording=True)
daemon.requests.put.assert_called_once_with(wake.Stop(3, "silence"))


# wakeword_stop_silence=0 disables auto-stop (Alt / max_hold still finish it).
with patch.object(wake, "WAKEWORD_STOP_SILENCE", 0):
    daemon, _, _ = listen([frame, frame, b""], times=[101, 101.15], recording=True)
daemon.requests.put.assert_not_called()


daemon, _, _ = listen([frame, b""], times=[100], detection=["private"], action="paste")
daemon.requests.put.assert_called_once_with(wake.Paste(3, wake.SCROLL_SEND_ENTER))


def shutdown(_):
    stop.set()
    raise OSError("private")


_, logs, state = listen(shutdown)
assert state == {"listener": "stopped"} and not logs
