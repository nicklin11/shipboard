"""Drive the real owner/worker handoffs with synthetic audio and event barriers."""
import fcntl
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from queue_helpers import complete, handoff

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import cli, daemon as sb, failed, logstate, realtime, stt


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    def record(wav):
        wav.write_bytes(b"sample")
        return Mock()

    for name, value in dict(
        LOCK_PATH=tmp_path / "lock", STT_QUEUE_MAX=3, KEY_BINDINGS=[], TINYASR_DIR="",
        KEEP_AUDIO_DIR=None, MIN_RECORDING=0, TAP_STOP_SILENCE=0,
        start_recording=Mock(side_effect=record), record_wav=record,
        stop_recording=Mock(), send_keys=Mock(), _notify=Mock(), _log=Mock(),
        SEND_ENTER=True, BOTH_SEND_ENTER=False,
    ).items():
        monkeypatch.setattr(sb, name, value)
    monkeypatch.setattr(failed, "FAILED_DIR", tmp_path / "failed")
    monkeypatch.setattr(logstate, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(logstate, "_snapshot", {})
    monkeypatch.setattr(logstate, "_last_sample", {})
    logstate._write_state(state="running")
    monkeypatch.setattr(stt, "transcribe", Mock(side_effect=lambda wav, **kw: wav.read_text()))
    monkeypatch.setattr(stt, "copy_to_clipboard", Mock())
    d = sb._Daemon()
    yield d
    d.shutdown()


def capture(d, name="A", **kwargs):
    assert d._start_record("x", "toggle", **kwargs)
    session = d._session
    (session.directory / "rec.wav").write_text(name)
    d._finish_record()
    handoff(d)
    return session


def block(mock):
    entered, release = threading.Event(), threading.Event()

    def wait(*args, **kwargs):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("test barrier")
        return "A"

    mock.side_effect = wait
    return entered, release


def state():
    return json.loads(logstate.STATE_PATH.read_text())


def test_capture_continues_while_stt_blocked_and_fifo_delivery(daemon):
    d = daemon
    started, resume = block(stt.transcribe)
    sending, sent = block(sb.send_keys)
    try:
        a = capture(d, autosend=True)
        assert started.wait(3)
        b, c = capture(d, "B"), capture(d, "C")
        assert len({s.directory for s in (a, b, c)}) == 3
        assert state()["queue_depth"] == 3 and state()["queued_jobs"] == 2
        stt.transcribe.side_effect = lambda wav: wav.read_text()
        resume.set()
        assert sending.wait(3)
        stt.transcribe.assert_called_once()
        stt.copy_to_clipboard.assert_called_once_with("A")
    finally:
        resume.set()
        sent.set()
    assert complete(d) == "copied"
    assert stt.copy_to_clipboard.call_args_list == [call("A"), call("B"), call("C")]
    sb.send_keys.assert_called_once_with(enter=False)
    assert all(s.lock.closed and not s.directory.exists() for s in (a, b, c))
    assert state()["queue_depth"] == 0


def test_full_queue_backpressure_reserves_before_capture(daemon, monkeypatch):
    monkeypatch.setattr(sb, "STT_QUEUE_MAX", 1)
    entered, release = block(stt.transcribe)
    try:
        capture(daemon)
        assert entered.wait(3)
        assert not daemon._start_record()
        sb.start_recording.assert_called_once()
        daemon._notices.submit(lambda: None).result(3)
        assert "queue full" in sb._notify.call_args.args[1]
    finally:
        release.set()
    complete(daemon)
    assert daemon._start_record()


def test_concurrent_stop_requests_finalize_once(daemon):
    d = daemon
    assert d._start_record()
    entered, release = block(sb.stop_recording)
    barrier = threading.Barrier(3)

    def publish(reason):
        barrier.wait(3)
        d.requests.put(sb.Stop(d.view.generation, reason))

    try:
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(publish, ("timeout", "silence", "key")))
        d._drain_requests()
        assert entered.wait(3)
        assert state()["capture"] == "finalizing"
        assert not d._start_record()
        stt.transcribe.assert_not_called()
    finally:
        release.set()
    complete(d)
    sb.stop_recording.assert_called_once()
    stt.transcribe.assert_called_once()


def test_stale_generation_and_old_completion_preserve_new_capture(daemon):
    d = daemon
    entered, release = block(stt.transcribe)
    try:
        capture(d)
        assert entered.wait(3)
        old = d.view.generation
        assert d._start_record(wake=True)
        before = state()
        d.requests.put(sb.Stop(old, "silence"))
    finally:
        release.set()
    complete(d)
    d._drain_requests()
    assert d.view.recording
    after = state()
    for key in ("capture", "state", "generation", "started", "trigger"):
        assert after[key] == before[key]
    assert after["processing_active"] == after["queued_jobs"] == 0


def test_manual_paste_and_external_exclusion_during_http(daemon, monkeypatch, tmp_path):
    d = daemon
    monkeypatch.setattr(cli, "LOCK_PATH", sb.LOCK_PATH)
    monkeypatch.setattr(cli, "SCROLL_SEND_ENTER", False)
    monkeypatch.setattr(cli, "send_keys", sb.send_keys)
    monkeypatch.setattr(sb, "LiveSession", Mock())
    entered, release = block(stt.transcribe)
    try:
        capture(d)
        assert entered.wait(3)
        d._start_live("x", "toggle", True)
        sb.LiveSession.assert_not_called()
        with sb.LOCK_PATH.open() as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        clip = tmp_path / "clip.wav"
        clip.write_bytes(b"sample")
        assert cli._process_main([str(clip), "--copy"]) != 0
        d._do_action("paste", "x", "tap")
        d.requests.put(sb.Paste(d.view.generation, False))
        d._drain_requests()
        d._manual.submit(lambda: None).result(3)
        assert cli._send_main() == 0
        assert sb.send_keys.call_args_list == [call(enter=True), call(enter=False), call(enter=False)]
        stt.copy_to_clipboard.assert_not_called()
    finally:
        release.set()
    complete(d)
    with sb.LOCK_PATH.open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("stage", ["decode", "copy", "send", "archive", "notice", "recovery"])
def test_failure_then_success_and_cleanup(daemon, monkeypatch, tmp_path, stage):
    error = ValueError("private")
    if stage == "archive":
        monkeypatch.setattr(sb, "KEEP_AUDIO_DIR", tmp_path / "archive")
        monkeypatch.setattr(sb.shutil, "copy", Mock(side_effect=error))
    elif stage == "notice":
        sb._notify.side_effect = error
    elif stage == "send":
        sb.send_keys.side_effect = error
    elif stage == "copy":
        stt.copy_to_clipboard.side_effect = [error, None]
    else:
        monkeypatch.setattr(sb, "transcribe_text", Mock(side_effect=[error, "B"]))
        if stage == "recovery":
            monkeypatch.setattr(sb, "save_failed", Mock(side_effect=error))
    a = capture(daemon, autosend=True)
    b = capture(daemon, "B")
    assert complete(daemon) == "copied"
    assert stt.copy_to_clipboard.call_args == call("B")
    assert [f.read_bytes() for f in failed.list_failed()] == (
        [b"A"] if stage in ("decode", "copy") else [])
    assert all(s.lock.closed and not s.directory.exists() for s in (a, b))
    assert "private" not in str(sb._log.call_args_list)
    assert state()["queue_depth"] == 0


def test_shutdown_cancels_active_queued_and_finalizing(daemon):
    d = daemon
    active, stopping = threading.Event(), threading.Event()

    def paused(event):
        def wait(*args):
            event.set()
            assert d._stop_event.wait(3)
            return "A"
        return wait

    stt.transcribe.side_effect = paused(active)
    a = capture(d)
    assert active.wait(3)
    b = capture(d, "B")
    sb.stop_recording.side_effect = paused(stopping)
    assert d._start_record()
    c = d._session
    d._finish_record()
    assert stopping.wait(3)
    d.shutdown()
    assert not d._jobs and not d._finalizing
    assert all(s.lock.closed and not s.directory.exists() for s in (a, b, c))
    assert sb.stop_recording.call_count == 3
    stt.transcribe.assert_called_once()
    stt.copy_to_clipboard.assert_not_called()
    sb.send_keys.assert_not_called()


def test_shutdown_after_copy_suppresses_send(daemon):
    entered = threading.Event()

    def copying(text):
        entered.set()
        assert daemon._stop_event.wait(3)

    stt.copy_to_clipboard.side_effect = copying
    a = capture(daemon, autosend=True)
    assert entered.wait(3)
    daemon.shutdown()
    sb.send_keys.assert_not_called()
    assert a.lock.closed and not a.directory.exists()


def test_playback_readiness_from_real_completion(daemon):
    d = daemon
    d._code_to_bind[1] = {"key": "x", "toggle": "playback"}
    event = Mock(code=1)
    entered, release = block(stt.transcribe)
    try:
        capture(d, playback=True)
        assert entered.wait(3)
        assert d._playback_busy(event)
        assert d._start_record("y", "hold")
    finally:
        release.set()
    complete(d)
    assert d._playback_ready_at > 0
    event.timestamp.return_value = d._playback_ready_at - .01
    assert d._playback_busy(event)
    event.timestamp.return_value = d._playback_ready_at + .01
    assert not d._playback_busy(event)


def test_shutdown_while_waiting_for_delivery_lock(daemon, monkeypatch):
    # Hold the same flock as an external --send. Observe the actual contention
    # before shutdown, then keep the lock held until the worker has exited.
    from shipboard import locks

    contended = threading.Event()
    real_flock = fcntl.flock

    def observe(file, flags):
        try:
            return real_flock(file, flags)
        except BlockingIOError:
            contended.set()
            raise

    with locks.delivery_lock(sb.LOCK_PATH):
        monkeypatch.setattr(fcntl, "flock", observe)
        session = capture(daemon, autosend=True)
        assert contended.wait(3)
        daemon.shutdown()
    assert session.lock.closed and not session.directory.exists()
    stt.copy_to_clipboard.assert_not_called()
    sb.send_keys.assert_not_called()


@pytest.mark.parametrize("stage", ["stop", "submit"])
def test_failed_handoff_releases_slot_and_saves_audio(daemon, monkeypatch, stage):
    from concurrent.futures import wait

    monkeypatch.setattr(sb, "STT_QUEUE_MAX", 1)
    with monkeypatch.context() as patch:
        if stage == "stop":
            patch.setattr(sb, "stop_recording", Mock(side_effect=OSError("stop")))
        else:
            patch.setattr(daemon._stt, "submit", Mock(side_effect=RuntimeError("submit")))
        assert daemon._start_record()
        session = daemon._session
        daemon._finish_record()
        assert not wait([daemon._finalizing.stopped], timeout=3).not_done
        daemon._drain_requests()
    if stage == "stop":
        session.proc.kill.assert_called_once()
        session.proc.wait.assert_called_once()
    assert session.lock.closed and not session.directory.exists()
    assert [f.read_bytes() for f in failed.list_failed()] == [b"sample"]
    assert state()["state"] == "error"
    capture(daemon, "B")
    assert complete(daemon) == "copied"
    stt.copy_to_clipboard.assert_called_once_with("B")


def setup_realtime(d, monkeypatch):
    monkeypatch.delenv("SHIPBOARD_REALTIME_IME", raising=False)
    d._engine = Mock()
    factory = Mock(side_effect=lambda *args: Mock())
    monkeypatch.setattr(sb, "Recognition", factory)
    monkeypatch.setattr(realtime, "focus", Mock(return_value=(7, 42)))
    monkeypatch.setattr(realtime, "Editor", Mock())
    monkeypatch.setattr(realtime, "copy_to_clipboard", Mock())
    monkeypatch.setattr(realtime, "DRY_RUN", False)

    def record(wav, recognition):
        wav.write_bytes(b"sample")
        proc = Mock(error=None)
        proc.poll.return_value = 0
        return proc

    monkeypatch.setattr(sb, "start_recording", record)
    return factory


def test_wake_draft_waits_for_ordinary_delivery(daemon, monkeypatch):
    d = daemon
    started, resume = block(stt.transcribe)
    try:
        capture(d)
        assert started.wait(3)
        factory = setup_realtime(d, monkeypatch)
        d.requests.put(sb.WakeStart(d.view.generation, False, realtime=True))
        d._drain_requests()
        b = d._session
        b.recognition.finish.return_value = "final"
        preview = factory.call_args.args[1]
        shown = threading.Event()
        b.output.preview = Mock(side_effect=lambda draft: shown.set())
        preview("old")
        preview("latest")
        d._paste(False)
        sb.send_keys.assert_not_called()
        assert b.output.deferred and b.output.pending == "latest"
    finally:
        resume.set()
    assert complete(d) == "copied"
    assert shown.wait(3)
    d._finish_record()
    preview("late")
    assert complete(d) == "sent"
    b.output.preview.assert_called_once_with("latest")
    b.recognition.end_input.assert_called_once()
    realtime.Editor.return_value.replace.assert_called_once_with("", "final")
    realtime.Editor.return_value.enter.assert_not_called()
    stt.copy_to_clipboard.assert_called_once_with("A")
    d._paste(False)
    sb.send_keys.assert_called_once_with(enter=False)


@pytest.mark.parametrize("changed", [False, True])
def test_realtime_admission_trace_during_delivery(daemon, monkeypatch, changed):
    lines = []
    monkeypatch.setattr(sb.latency, "enabled", lambda sid: sb.latency.Trace(sid, sink=lines.append))
    monkeypatch.setattr(sb, "BOTH_SEND_ENTER", True)
    factory = setup_realtime(daemon, monkeypatch)
    factory.side_effect = [Mock(**{"finish.return_value": text}) for text in ("first", "second")]
    started, release = block(realtime.Editor.return_value.enter)
    try:
        a = capture(daemon, realtime=True)
        assert started.wait(3)
        assert daemon._start_record(realtime=True)
        b = daemon._session
        b.recognition.seq = 1
        factory.call_args.args[1]("draft")
        assert b.output.deferred and b.output.pending == "draft"
        daemon._finish_record()
        handoff(daemon)
        capture(daemon, "third", playback=True)
        assert not daemon._start_record(realtime=True)
        assert lines[-1].endswith("stage=reject_full")
        realtime.copy_to_clipboard.assert_called_once_with("first")
        b.recognition.finish.assert_not_called()
        if changed:
            realtime.focus.return_value = 8
    finally:
        release.set()
    assert complete(daemon) == "copied"
    assert realtime.Editor.return_value.enter.call_args_list == (
        [call("first")] if changed else [call("first"), call("second")])
    assert realtime.copy_to_clipboard.call_args_list == (
        [call("first"), call("second")])
    stt.copy_to_clipboard.assert_called_once_with("third")
    assert a.draft_lock.closed and b.draft_lock.closed
    assert any(a.id in line and line.endswith("stage=complete") for line in lines)


def test_shutdown_discards_deferred_draft(daemon, monkeypatch):
    started, release = block(stt.transcribe)
    try:
        capture(daemon)
        assert started.wait(3)
        factory = setup_realtime(daemon, monkeypatch)
        assert daemon._start_record(realtime=True)
        b = daemon._session
        factory.call_args.args[1]("pending")
        assert b.output.pending == "pending"
        daemon._finish_record()
        handoff(daemon)
        with ThreadPoolExecutor(1) as pool:
            stopping = pool.submit(daemon.shutdown)
            try:
                assert daemon._stop_event.wait(3)
            finally:
                release.set()
            stopping.result(3)
    finally:
        release.set()
    assert b.output.closed and b.draft_lock.closed and not b.directory.exists()
    realtime.Editor.return_value.replace.assert_not_called()
    realtime.copy_to_clipboard.assert_not_called()


def test_hold_released_during_teardown_is_not_replayed(daemon, monkeypatch):
    d = daemon
    monkeypatch.setattr(d, "_binding_for", lambda code: {
        "key": "rightalt", "hold": "realtime_send", "tap": "paste", "hold_threshold": .1})
    monkeypatch.setattr(sb, "_still_pressed", lambda devices, code: True)
    started, release = block(sb.stop_recording)
    assert d._start_record()
    d._finish_record()
    try:
        assert started.wait(3)
        d._on_key_press(100, 1)
        d._expire_pending_holds(1.2, [])
        d._on_key_release(100, 1.3)
        d._notices.submit(lambda: None).result(3)
        assert "still stopping" in sb._notify.call_args.args[1]
    finally:
        release.set()
    complete(d)
    d._expire_pending_holds(2, [])
    d._manual.submit(lambda: None).result(3)
    sb.start_recording.assert_called_once()
    sb.send_keys.assert_not_called()


def test_rightalt_stops_on_down_with_real_owner_cleanup(daemon, monkeypatch):
    d = daemon
    monkeypatch.setattr(sb, "STOP_GUARD", 0)
    monkeypatch.setattr(d, "_binding_for", lambda code: {
        "key": "rightalt", "hold": "realtime_send", "tap": "paste",
        "double_tap": "record", "double_tap_window": .25, "hold_threshold": .25})

    def press(now):
        d._key_down[100] = now
        d._on_key_press(100, now)

    press(1.)
    d._on_key_release(100, 1.05)
    press(1.15)
    d._on_key_release(100, 1.2)
    assert d.view.recording
    press(3.)
    assert d._finalizing
    assert complete(d) == "copied"
    assert d._note_release(100, 3.4)
    d._on_key_release(100, 3.4)
    press(3.5)
    d._on_key_release(100, 3.55)
    d._expire_pending_taps(4.)
    d._manual.submit(lambda: None).result(3)
    sb.stop_recording.assert_called_once()
    stt.copy_to_clipboard.assert_called_once()
    sb.send_keys.assert_not_called()
    assert not d._key_down and not d._pending_hold and not d._pending_tap


@pytest.mark.parametrize("enter", [False, True])
@pytest.mark.parametrize("case", ["changed", "same", "empty", "fallback",
                                  "focus", "cancelled", "delivery_error", "stt_error"])
def test_realtime_ptt_release(daemon, monkeypatch, case, enter):
    d = daemon
    setup_realtime(d, monkeypatch)
    monkeypatch.setenv("SHIPBOARD_REALTIME_IME", "1")
    client = Mock(changed=False, lost=False, sensitive=False, reason=None)
    connect = Mock(return_value=client if case != "fallback" else None)
    monkeypatch.setattr(realtime.ime, "connect", connect)
    monkeypatch.setattr(sb, "BOTH_SEND_ENTER", enter)
    monkeypatch.setattr(sb, "SEND_ENTER", not enter)
    monkeypatch.setattr(d, "_binding_for", lambda code: {
        "key": "rightalt", "hold": "realtime_send", "hold_threshold": .1})
    monkeypatch.setattr(sb, "_still_pressed", lambda devices, code: True)

    d._on_key_press(100, 1)
    d._expire_pending_holds(1.2, [])
    session = d._session
    events = Mock()
    editor = realtime.Editor.return_value
    events.attach_mock(editor.replace, "replace")
    events.attach_mock(editor.enter, "enter")
    events.attach_mock(session.recognition.finish, "recognize")
    session.output.preview("draft")
    events.reset_mock()
    final = {"same": "draft", "empty": " "}.get(case, "final")
    session.recognition.finish.return_value = final
    if case == "focus":
        realtime.focus.return_value = (8, 42)
    if case == "cancelled":
        session.recognition.finish.side_effect = lambda: (d._stop_event.set(), final)[1]
    if case == "delivery_error":
        client.update.side_effect = OSError("Commit failed")
    if case == "stt_error":
        session.recognition.finish.side_effect = RuntimeError("TinyASR failed")

    d._on_key_release(100, 1.3)
    d._on_key_release(100, 1.4)
    complete(d)
    sb.send_keys.assert_not_called()
    connect.assert_called_once_with()
    if case == "fallback":
        assert events.mock_calls == [
            call.recognize(), call.replace("draft", final)] + ([call.enter(final)] if enter else [])
    else:
        editor.replace.assert_not_called()
        if case in ("changed", "same"):
            assert client.update.call_args.args == (final, True)
        if enter and case in ("changed", "same"):
            editor.enter.assert_called_once_with(final)
        else:
            editor.enter.assert_not_called()
    session.recognition.finish.assert_called_once_with()


@pytest.mark.parametrize("enter,cancel", [(True, False), (False, False), (True, True)])
def test_rightalt_paste_through_uinput(daemon, monkeypatch, enter, cancel):
    """Single tap uses the global setting even when hold uses its opposite."""
    from evdev import ecodes as e
    from shipboard import actions, platform_adapters as platform

    ui = Mock()
    monkeypatch.setattr(platform, "_keyboard_device", lambda: ui)
    monkeypatch.setattr(platform, "get_inject_backend", lambda: platform._inject_uinput)
    monkeypatch.setattr(actions, "DRY_RUN", False)
    monkeypatch.setattr(sb, "send_keys", lambda **kw: actions.send_keys("ctrl+shift+v", **kw))
    monkeypatch.setattr(sb, "SEND_ENTER", enter)
    monkeypatch.setattr(sb, "BOTH_SEND_ENTER", not enter)
    monkeypatch.setattr(daemon, "_binding_for", lambda code: {
        "key": "rightalt", "tap": "paste", "hold": "realtime_send",
        "double_tap": "record", "double_tap_window": .35, "hold_threshold": .45})
    daemon._key_down[100] = 1.
    daemon._on_key_press(100, 1.)
    daemon._on_key_release(100, 1.05)
    daemon._expire_pending_taps(1.3)
    assert daemon._pending_tap
    if cancel:
        daemon._stop_event.set()
    daemon._expire_pending_taps(1.5)
    daemon._expire_pending_taps(2.)
    daemon._manual.submit(lambda: None).result(3)
    keys = [(e.KEY_LEFTCTRL, 1), (e.KEY_LEFTSHIFT, 1), (e.KEY_V, 1),
            (e.KEY_V, 0), (e.KEY_LEFTCTRL, 0), (e.KEY_LEFTSHIFT, 0)]
    if enter:
        keys.extend([(e.KEY_ENTER, 1), (e.KEY_ENTER, 0)])
    expected = [event for key, value in keys
                for event in (call.write(e.EV_KEY, key, value), call.syn())]
    assert ui.mock_calls == ([] if cancel else expected)
    sb.start_recording.assert_not_called()


@pytest.mark.parametrize("action,enter", [
    ("record", True), ("record_send", False), ("record_send", True)])
@pytest.mark.parametrize("cancel", [False, True])
def test_record_action_enter_policy(daemon, monkeypatch, action, enter, cancel):
    monkeypatch.setattr(sb, "SEND_ENTER", not enter)
    monkeypatch.setattr(sb, "BOTH_SEND_ENTER", enter)
    daemon._do_action(action, "rightalt", "hold")
    if cancel:
        stt.transcribe.side_effect = lambda *a, **kw: (daemon._stop_event.set(), "A")[1]
    daemon._finish_record()
    complete(daemon)
    if cancel:
        stt.copy_to_clipboard.assert_not_called()
    else:
        stt.copy_to_clipboard.assert_called_once()
    if action == "record_send" and not cancel:
        sb.send_keys.assert_called_once_with(enter=enter)
    else:
        sb.send_keys.assert_not_called()
