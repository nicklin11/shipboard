#!/usr/bin/env python3
"""Transcript text stays out of notifications/logs/state by default (#31)."""
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from shipboard import stt  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (f"  {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


stt.transcribe = lambda wav: "my secret password is hunter2"
stt.copy_to_clipboard = lambda text: None

stt.SHOW_TRANSCRIPT = False
text, preview = stt._transcribe_copy(Path("x.wav"))
check("full text is still returned/copied", text == "my secret password is hunter2")
check("default preview has no transcript text",
      "hunter2" not in preview and preview == "29 chars", preview)

stt.SHOW_TRANSCRIPT = True
_, preview = stt._transcribe_copy(Path("x.wav"))
check("show_transcript=true shows the text", preview == "my secret password is hunter2")
stt.transcribe = lambda wav: "x" * 150
_, preview = stt._transcribe_copy(Path("x.wav"))
check("preview truncated at 100 chars", preview == "x" * 100 + "…")

print()
if failures:
    print(f"{len(failures)} FAILED: " + ", ".join(failures))
    raise SystemExit(1)
print("all transcript privacy checks passed")

# Even with previews enabled, lifecycle traces contain only metadata.
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from shipboard import daemon as sb


def record(path):
    path.write_bytes(b"fixture")
    return object()


with tempfile.TemporaryDirectory() as directory:
    logs = []
    clock = Mock(monotonic=Mock(return_value=10.0))
    with patch.multiple(sb, LOCK_PATH=Path(directory) / "lock", KEEP_AUDIO_DIR=None,
                        start_recording=record, record_wav=record, time=clock,
                        _notify=Mock(), _log=logs.append, _write_state=Mock(),
                        stop_recording=Mock(), send_keys=Mock(),
                        _transcribe_copy=Mock(return_value=("hunter2", "hunter2"))):
        daemon = sb._Daemon()
        assert daemon._start_record(wake=True, autosend=True)
        session = daemon._session
        clock.monotonic.return_value += sb.MAX_HOLD + 1
        daemon._finish_record(reason="max_hold")
        # capture is released after finalization; next recording may start while STT/delivery runs
        assert daemon._start_record("x", "hold")
        session2 = daemon._session
        daemon._finish_record(reason="release")
        daemon.wait_for_stt()
        sb.send_keys.assert_called_once_with(enter=sb.BOTH_SEND_ENTER)
        assert session.lock.closed
        assert not session.directory.exists()
        assert session2.lock.closed
        assert not session2.directory.exists()
        session_logs = [l for l in logs if f"session={session.id}" in l]
        assert all("trigger=wake" in line for line in session_logs)
        assert any("reason=max_hold" in l for l in session_logs)
        assert any("delivery=sent" in l for l in session_logs)
        assert "hunter2" not in str(logs)

        for mode in ("hold", "toggle", "tap"):
            logs.clear()
            assert daemon._start_record("x", mode)
            session = daemon._session
            clock.monotonic.return_value += 2
            daemon._finish_record(generation=daemon._rec_gen - 1, reason="silence")
            assert daemon._session is session
            barrier = threading.Barrier(3)
            sb.stop_recording.reset_mock()
            sb._transcribe_copy.reset_mock()

            def finish(reason):
                barrier.wait(timeout=5)
                daemon._finish_record(reason=reason)

            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(finish, ["silence", "release", "max_hold"]))
            daemon.wait_for_stt()
            assert sum("complete" in line for line in logs) == 1
            sb.stop_recording.assert_called_once()
            sb._transcribe_copy.assert_called_once()
            assert session.lock.closed and not session.directory.exists()

        assert daemon._start_record("x", "toggle", playback=True)
        clock.monotonic.return_value += 2
        sb._transcribe_copy.side_effect = RuntimeError("private backend exception")
        with patch.object(sb, "save_failed", return_value=Path("private")) as save:
            daemon._finish_record()
            daemon.wait_for_stt()
            save.assert_called_once()
        assert "processing=stt_error" in logs[-1] and "private" not in str(logs)
        sb._transcribe_copy.side_effect = sb.ClipboardError("private clipboard")
        assert daemon._start_record("x", "hold")
        clock.monotonic.return_value += 2
        with patch.object(sb, "save_failed", return_value=None):
            daemon._finish_record()
            daemon.wait_for_stt()
        assert "processing=ok delivery=copy_error" in logs[-1]
        sb._transcribe_copy.side_effect = None
        sb.send_keys.side_effect = RuntimeError("private injection")
        assert daemon._start_record(wake=True, autosend=True)
        session = daemon._session
        clock.monotonic.return_value += 2
        daemon._finish_record(reason="silence")
        daemon.wait_for_stt()
        assert session.lock.closed and "delivery=send_error" in logs[-1]
        assert "private" not in str(logs)
        assert daemon._start_record(wake=True)
        session = daemon._session
        daemon.shutdown()
        daemon.wait_for_stt()
        assert "processing=cancelled" in logs[-1]
        assert session.lock.closed and not session.directory.exists()
