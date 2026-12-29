"""Issue #53. Run under pytest or directly."""

import fcntl
import os
import subprocess
import sys
from queue_helpers import complete, handoff
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import audio, daemon as sb, failed, ns, stt


class RecordingOwner(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = Mock(monotonic=Mock(return_value=10.), time=Mock(return_value=100.))
        self.enterContext(patch.multiple(
            sb, LOCK_PATH=self.root / "lock", KEEP_AUDIO_DIR=None,
            KEY_BINDINGS=[], TINYASR_DIR="", TAP_STOP_SILENCE=0, STOP_GUARD=0, MIN_RECORDING=.5,
            time=self.clock, _log=Mock(), _notify=Mock(), _write_state=Mock(),
            start_recording=Mock(side_effect=self.record), stop_recording=Mock(),
            send_keys=Mock(), BOTH_SEND_ENTER=False, SEND_ENTER=True,
        ))
        self.enterContext(patch.multiple(stt, transcribe=Mock(return_value="private"),
                                         copy_to_clipboard=Mock()))
        self.enterContext(patch.object(failed, "FAILED_DIR", self.root / "failed"))
        self.d = sb._Daemon()
        self.addCleanup(self.d.shutdown)

    @staticmethod
    def record(wav):
        wav.write_bytes(b"fixture")
        return object()

    def advance(self):
        self.clock.monotonic.return_value += 2

    def complete(self, session, state):
        self.assertEqual(complete(self.d), state)
        self.d._drain_requests()
        self.assertFalse(self.d.view.busy)
        self.assertTrue(session.lock.closed)
        self.assertFalse(session.directory.exists())
        self.assertEqual(sb._write_state.call_args.kwargs["state"], state)

    def test_key_gestures_and_late_release(self):
        d = self.d
        for mode in ("hold", "tap", "toggle"):
            with self.subTest(mode=mode):
                d._code_to_bind[1] = {"key": "rightalt", mode: "record_send"}
                d._on_key_press(1)
                if mode == "hold":
                    d._hold_fired.add(1)
                    d._do_action("record_send", "rightalt", mode)
                else:
                    d._on_key_release(1)
                session = d._session
                self.assertEqual(session.mode, mode)
                self.advance()
                if mode == "tap":
                    d._on_key_press(1)
                    d.requests.put(sb.Stop(d.view.generation, "silence"))
                    d._drain_requests()
                elif mode == "toggle":
                    d._on_key_press(1)
                else:
                    d._on_key_release(1)
                self.complete(session, "sent")
                if mode == "tap":
                    self.assertFalse(d._note_release(1, 15.))
                self.assertIsNone(d._session)
        self.assertEqual(sb.send_keys.call_args_list, [call(enter=False)] * 3)

    def test_wake_identity_and_competing_stops(self):
        d = self.d
        for send in (False, True):
            idle = d.view.generation
            d.requests.put(sb.WakeStart(idle, send))
            d._drain_requests()
            session = d._session
            self.assertEqual(session.trigger, "wake")
            self.assertEqual(session.autosend, send)
            self.advance()
            d.requests.put(sb.Stop(idle, "silence"))
            d._drain_requests()
            self.assertIs(d._session, session)
            for reason in ("max_hold", "silence", "release"):
                d.requests.put(sb.Stop(d.view.generation, reason))
            d._drain_requests()
            self.complete(session, "sent" if send else "copied")
            d.requests.put(sb.WakeStart(idle, True))
            d.requests.put(sb.Paste(idle, True))
            d._drain_requests()
            self.assertIsNone(d._session)
        self.assertEqual(sb.stop_recording.call_count, 2)
        self.assertEqual(stt.transcribe.call_count, 2)
        self.assertEqual(stt.copy_to_clipboard.call_count, 2)
        sb.send_keys.assert_called_once_with(enter=False)
        self.assertNotIn("private", str(sb._log.call_args_list))

    def test_exclusive_delivery_and_ordered_paste(self):
        d = self.d
        entered, release = threading.Event(), threading.Event()

        def inject(**kwargs):
            entered.set()
            self.assertTrue(release.wait(3))

        sb.send_keys.side_effect = inject
        d._start_record(wake=True, autosend=True)
        session = d._session
        self.advance()
        d._finish_record(reason="max_hold")
        handoff(d)
        try:
            self.assertTrue(entered.wait(3))
            self.assertFalse(d.view.busy)
            with patch.object(sb, "LiveSession") as live:
                d._start_live("x", "toggle", False)
                live.assert_not_called()
            with sb.LOCK_PATH.open() as lock, self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            d._do_action("paste", "x", "tap")
            d._drain_requests()
            sb.send_keys.assert_called_once_with(enter=False)
        finally:
            release.set()
        self.complete(session, "sent")
        d.requests.put(sb.Paste(d.view.generation, False))
        d._drain_requests()
        d._manual.submit(lambda: None).result(timeout=3)
        self.assertEqual(sb.send_keys.call_args_list,
                         [call(enter=False), call(enter=True), call(enter=False)])

    def test_shutdown_during_http_suppresses_copy_and_send(self):
        d = self.d
        entered = threading.Event()

        def slow(wav):
            entered.set()
            self.assertTrue(d._stop_event.wait(3))
            return "private"

        stt.transcribe.side_effect = slow
        d._start_record(wake=True, autosend=True)
        session = d._session
        self.advance()
        d._finish_record()
        handoff(d)
        self.assertTrue(entered.wait(3))
        d.shutdown()
        d.shutdown()
        stt.copy_to_clipboard.assert_not_called()
        sb.send_keys.assert_not_called()
        sb.stop_recording.assert_called_once()
        self.assertTrue(session.lock.closed)
        self.assertFalse(session.directory.exists())

    def test_short_empty_failed_and_recovery(self):
        d = self.d
        sb._notify.side_effect = RuntimeError("private")
        for case, state in (("short", "idle"), ("empty", "error"),
                            ("offline", "error"), ("success", "copied")):
            self.assertTrue(d._start_record("x", "hold"))
            session = d._session
            if case != "short":
                self.advance()
            if case == "empty":
                (session.directory / "rec.wav").write_bytes(b"")
            stt.transcribe.side_effect = OSError("private") if case == "offline" else None
            d._finish_record()
            self.complete(session, state)
        saved, = failed.list_failed()
        self.assertEqual(saved.read_bytes(), b"fixture")
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(stt.transcribe.call_count, 2)
        stt.copy_to_clipboard.assert_called_once()

    def test_stalled_meter_shutdown(self):
        d = self.d
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, write_fd)
        pipe = self.enterContext(os.fdopen(read_fd, "rb"))
        proc = Mock(stdout=pipe)
        opened = threading.Event()
        with (patch.object(ns, "open_stream", side_effect=lambda cmd: opened.set() or proc),
              patch.object(sb, "new_vad", return_value=None),
              patch.object(sb, "TAP_STOP_SILENCE", 1)):
            d._do_action("record", "x", "toggle")
            self.assertTrue(opened.wait(3))
            d.shutdown()
        self.assertTrue(pipe.closed)
        proc.terminate.assert_called_once()
        proc.wait.assert_called_once()
        stt.transcribe.assert_not_called()

    def test_loop_owns_wake_start_and_max_hold_without_keyboard(self):
        d = self.d
        d.requests.put(sb.WakeStart(0, True))
        steps = iter(("recording", "finalizing", "idle"))

        def poll(_):
            phase = next(steps)
            self.assertEqual(d.view.phase, phase)
            if phase == "recording":
                self.clock.monotonic.return_value += sb.MAX_HOLD + 1
            elif phase == "finalizing":
                complete(d)
            else:
                d.exit_requested = True

        self.clock.sleep.side_effect = poll
        with patch.multiple(sb, WAKEWORD_ENABLED=False, _watch_devices=Mock(return_value=[])):
            d.run()
        sb.send_keys.assert_called_once_with(enter=False)
        self.assertIn("trigger=wake", str(sb._log.call_args_list))
        self.assertIn("reason=max_hold", str(sb._log.call_args_list))

    def test_partial_noise_start_reaps_children(self):
        chain = Mock()
        with (patch.object(ns, "open_stream", return_value=chain),
              patch.object(audio.wave, "open", side_effect=OSError),
              self.assertRaises(OSError)):
            audio._PcmRecorder(self.root / "sample.wav")
        chain.terminate.assert_called_once()
        chain.wait.assert_called_once()
        chain.stdout.close.assert_called_once()

    def test_recorder_timeout_reaps_after_kill(self):
        proc = Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("recorder", 5), 0]
        audio.stop_recording(proc)
        proc.kill.assert_called_once()
        self.assertEqual(proc.wait.call_args_list, [call(timeout=5), call()])


if __name__ == "__main__":
    unittest.main(verbosity=2)
