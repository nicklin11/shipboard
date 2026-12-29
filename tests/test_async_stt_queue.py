import sys
import threading
import time
from pathlib import Path
from unittest.mock import Mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from shipboard import daemon as sbd


class _Proc:
    def __init__(self):
        self.signals = []
        self._done = False

    def poll(self):
        return 0 if self._done else None

    def send_signal(self, sig):
        self.signals.append(sig)
        self._done = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self._done = True


def _mk_daemon(tmp_path, monkeypatch, *, queue_max=4):
    monkeypatch.setattr(sbd, "LOCK_PATH", str(tmp_path / "lock"))
    monkeypatch.setattr(sbd, "STT_QUEUE_MAX", queue_max)
    monkeypatch.setattr(sbd, "KEEP_AUDIO_DIR", None)
    monkeypatch.setattr(sbd, "MIN_RECORDING", 0.0)
    monkeypatch.setattr(sbd, "MAX_HOLD", 999.0)
    monkeypatch.setattr(sbd, "_log", lambda *a, **k: None)
    monkeypatch.setattr(sbd, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(sbd, "_write_state", lambda **k: None)
    d = sbd._Daemon()
    # rebuild semaphore to honor patched max in this test
    d._stt_slots = threading.BoundedSemaphore(queue_max)
    return d


def _start_fake(d, monkeypatch, name="rec.wav", payload=b"voice"):
    proc = _Proc()

    def fake_start(path):
        path.write_bytes(payload)
        return proc

    monkeypatch.setattr(sbd, "start_recording", fake_start)
    monkeypatch.setattr(sbd, "stop_recording", lambda p: p.send_signal(2))
    assert d._start_record(key="k", mode="toggle", autosend=False)
    return d._session, proc


def test_capture_continues_while_stt_blocked_and_fifo_delivery(tmp_path, monkeypatch):
    d = _mk_daemon(tmp_path, monkeypatch, queue_max=4)
    events = []
    allow = {"A": threading.Event(), "B": threading.Event(), "C": threading.Event()}
    copied = []
    copy_gate = threading.Event()
    send_gate = threading.Event()

    def fake_transcribe(wav, language=None):
        name = Path(wav).read_bytes().decode()
        events.append(("stt_start", name))
        assert allow[name].wait(timeout=5)
        events.append(("stt_end", name))
        return f"text-{name}"

    def fake_copy(text):
        copied.append(("copy", text))
        if text == "text-A":
            assert copy_gate.wait(timeout=5)
        events.append(("copied", text))

    def fake_send_keys(enter=False):
        events.append(("sent", enter))
        send_gate.set()

    monkeypatch.setattr(sbd, "transcribe_text", fake_transcribe)
    monkeypatch.setattr(sbd, "copy_to_clipboard", fake_copy)
    monkeypatch.setattr(sbd, "send_keys", fake_send_keys)

    sA, _ = _start_fake(d, monkeypatch, payload=b"A")
    d._finish_record()  # A finalized and enqueued
    assert not d.recording  # capture idle after finalize

    # While A is blocked in STT, capture B and C.
    monkeypatch.setattr(sbd, "start_recording", lambda path: (path.write_bytes(b"B"), _Proc())[1])
    assert d._start_record(key="k", mode="toggle", autosend=False)
    d._finish_record()
    monkeypatch.setattr(sbd, "start_recording", lambda path: (path.write_bytes(b"C"), _Proc())[1])
    assert d._start_record(key="k", mode="toggle", autosend=True)
    d._finish_record()

    # Only A has started STT (one worker).
    time.sleep(0.05)
    assert events.count(("stt_start", "A")) == 1
    assert ("stt_start", "B") not in events
    assert d._stt_depth()[2] >= 2

    # Finish A; B should start next, not C.
    allow["A"].set()
    time.sleep(0.05)
    assert ("stt_start", "B") not in events  # A waiting for delivery ack
    # Let A copy proceed; A is copy-only so delivery completes after copy.
    copy_gate.set()
    allow["B"].set()
    allow["C"].set()
    assert d.wait_for_stt(timeout=5)

    # FIFO by job order.
    assert [e for e in events if e[0] == "stt_start"] == [("stt_start", "A"), ("stt_start", "B"), ("stt_start", "C")]
    assert [e for e in events if e[0] == "stt_end"] == [("stt_end", "A"), ("stt_end", "B"), ("stt_end", "C")]
    # Delivery order follows FIFO (A copied before B copied before C sent).
    copied_texts = [t for k, t in copied]
    assert copied_texts == ["text-A", "text-B", "text-C"]
    assert events.index(("copied", "text-A")) < events.index(("copied", "text-B")) < events.index(("copied", "text-C"))
    assert ("sent", True) in events
    d.shutdown()


def test_full_queue_backpressure_reserves_before_capture(tmp_path, monkeypatch):
    d = _mk_daemon(tmp_path, monkeypatch, queue_max=1)
    block = threading.Event()
    monkeypatch.setattr(sbd, "transcribe_text", lambda wav, language=None: (block.wait(5), "ok")[1])
    monkeypatch.setattr(sbd, "copy_to_clipboard", lambda text: None)
    monkeypatch.setattr(sbd, "send_keys", lambda enter=False: None)

    _start_fake(d, monkeypatch, payload=b"A")
    d._finish_record()  # occupies the only slot (active)

    # Queue full: cannot start new recording; no temp dir/recording started.
    started = {"n": 0}
    def fake_start(path):
        started["n"] += 1
        path.write_bytes(b"B")
        return _Proc()
    monkeypatch.setattr(sbd, "start_recording", fake_start)
    assert d._start_record(key="k", mode="tap") is False
    assert started["n"] == 0
    assert not d.recording

    block.set()
    assert d.wait_for_stt(timeout=5)
    d.shutdown()


def test_concurrent_stop_requests_finalize_once(tmp_path, monkeypatch):
    d = _mk_daemon(tmp_path, monkeypatch)
    monkeypatch.setattr(sbd, "transcribe_text", lambda wav, language=None: "ok")
    monkeypatch.setattr(sbd, "copy_to_clipboard", lambda text: None)
    monkeypatch.setattr(sbd, "send_keys", lambda enter=False: None)

    proc = _Proc()
    monkeypatch.setattr(sbd, "start_recording", lambda path: (path.write_bytes(b"x"), proc)[1])
    monkeypatch.setattr(sbd, "stop_recording", lambda p: p.send_signal(2))
    assert d._start_record(key="k", mode="toggle")
    gen = d._rec_gen

    barrier = threading.Barrier(3)
    def finish(reason):
        barrier.wait(timeout=5)
        d._finish_record(generation=gen, reason=reason)
    threads = [threading.Thread(target=finish, args=(r,)) for r in ("silence", "release", "max_hold")]
    for t in threads: t.start()
    for t in threads: t.join(timeout=5)
    assert d.wait_for_stt(timeout=5)

    assert len(proc.signals) == 1
    # one job queued/processed
    # queue drained and no stray jobs
    assert d._stt_depth()[2] == 0
    d.shutdown()


def test_stale_generation_does_not_stop_new_session(tmp_path, monkeypatch):
    d = _mk_daemon(tmp_path, monkeypatch)
    monkeypatch.setattr(sbd, "transcribe_text", lambda wav, language=None: Path(wav).read_bytes().decode())
    copied = []
    monkeypatch.setattr(sbd, "copy_to_clipboard", lambda text: copied.append(text))
    monkeypatch.setattr(sbd, "send_keys", lambda enter=False: None)

    # Session A
    proc_a = _Proc()
    monkeypatch.setattr(sbd, "start_recording", lambda path: (path.write_bytes(b"A"), proc_a)[1])
    monkeypatch.setattr(sbd, "stop_recording", lambda p: p.send_signal(2))
    assert d._start_record(key="k", mode="toggle")
    gen_a = d._rec_gen
    d._finish_record(generation=gen_a)
    assert d.wait_for_stt(timeout=5)

    # Session B
    proc_b = _Proc()
    monkeypatch.setattr(sbd, "start_recording", lambda path: (path.write_bytes(b"B"), proc_b)[1])
    assert d._start_record(key="k", mode="toggle")
    # stale callback from A
    d._finish_record(generation=gen_a)
    assert d.recording is True
    assert d._session is not None
    # real B finish
    d._finish_record()
    assert d.wait_for_stt(timeout=5)
    assert copied == ["A", "B"]
    d.shutdown()


def test_failure_then_success_and_shutdown_cleanup(tmp_path, monkeypatch):
    d = _mk_daemon(tmp_path, monkeypatch)
    calls = {"n": 0}
    def fake_transcribe(wav, language=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return "ok"
    monkeypatch.setattr(sbd, "transcribe_text", fake_transcribe)
    copied = []
    monkeypatch.setattr(sbd, "copy_to_clipboard", lambda text: copied.append(text))
    monkeypatch.setattr(sbd, "send_keys", lambda enter=False: None)
    monkeypatch.setattr(sbd, "save_failed", lambda wav: None)

    _start_fake(d, monkeypatch, payload=b"A")
    d._finish_record()
    _start_fake(d, monkeypatch, payload=b"B")
    d._finish_record()
    assert d.wait_for_stt(timeout=5)
    assert copied == ["ok"]  # only second delivered
    # worker survived failure
    d.shutdown()


def test_cancel_queued_job_prevents_delivery(tmp_path, monkeypatch):
    d = _mk_daemon(tmp_path, monkeypatch, queue_max=4)
    block = threading.Event()
    started = threading.Event()
    def fake_transcribe(wav, language=None):
        name = Path(wav).read_bytes().decode()
        if name == "A":
            started.set()
            block.wait(timeout=5)
            return "text-A"
        return f"text-{name}"
    copied = []
    monkeypatch.setattr(sbd, "transcribe_text", fake_transcribe)
    monkeypatch.setattr(sbd, "copy_to_clipboard", lambda text: copied.append(text))
    monkeypatch.setattr(sbd, "send_keys", lambda enter=False: None)

    _start_fake(d, monkeypatch, payload=b"A")
    d._finish_record()
    assert started.wait(timeout=5)
    _start_fake(d, monkeypatch, payload=b"B")
    d._finish_record()
    # cancel queued B
    with d._stt_lock:
        for job in list(d._stt_jobs):
            if job.session is not None and job.wav.read_bytes() == b"B":
                job.cancelled.set()
    block.set()
    assert d.wait_for_stt(timeout=5)
    assert "text-B" not in copied
    assert "text-A" in copied
    d.shutdown()


def test_shutdown_drains_pending_and_cleans_session(tmp_path, monkeypatch):
    d = _mk_daemon(tmp_path, monkeypatch)
    block = threading.Event()
    monkeypatch.setattr(sbd, "transcribe_text", lambda wav, language=None: (block.wait(5), "ok")[1])
    monkeypatch.setattr(sbd, "copy_to_clipboard", lambda text: None)
    monkeypatch.setattr(sbd, "send_keys", lambda enter=False: None)

    session, _ = _start_fake(d, monkeypatch, payload=b"A")
    d._finish_record()
    # active job is blocked in STT; shutdown should cancel and join boundedly
    t = threading.Thread(target=d.shutdown)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive()
    # lock/dir cleaned eventually (worker finally)
    block.set()
    deadline = time.time() + 2
    while time.time() < deadline and not session.lock.closed:
        time.sleep(0.01)
    assert session.lock.closed
    deadline = time.time() + 2
    while time.time() < deadline and session.directory.exists():
        time.sleep(0.01)
    assert not session.directory.exists()
