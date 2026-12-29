"""Playback and microphone bindings share key timing but never share audio."""

import fcntl
import io
import subprocess
import sys
from queue_helpers import complete
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import config, daemon, live
from shipboard.live import hotkey

SHIFT = daemon._key_code("rightshift")
ALT = daemon._key_code("rightalt")


class HotkeyTests(unittest.TestCase):
    def setUp(self):
        bindings = config._parse_key_bindings({"key_bind": [
            {"key": "rightalt", "hold": "record_send", "toggle": "record"},
            {"key": "rightshift", "hold": "live_paste", "toggle": "live"},
        ]})
        self.lock = Path(self.enterContext(tempfile.TemporaryDirectory())) / "lock"
        self.ready = threading.Event()

        def feed(audio, recognizer, language, update):
            update("черно", False)
            self.ready.set()
            audio.read()  # the recorder closes on stop
            update("черновик", True)

        def recorder(serial):
            return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"],
                                    stdout=subprocess.PIPE)

        self.enterContext(patch.object(daemon, "KEY_BINDINGS", bindings))
        self.enterContext(patch.object(daemon, "STOP_GUARD", 0))
        self.enterContext(patch.object(daemon, "_notify"))
        self.enterContext(patch.object(daemon, "LOCK_PATH", self.lock))
        self.mic = self.enterContext(patch.object(daemon, "start_recording"))
        self.enterContext(patch.object(hotkey, "LOCK_PATH", self.lock))
        self.enterContext(patch.object(daemon, "_write_state"))
        self.enterContext(patch.object(hotkey, "_notify"))
        self.enterContext(patch.object(hotkey, "LIVE_LANGUAGE", "ru"))
        self.enterContext(patch.object(hotkey.model, "load_recognizer"))
        self.feed = self.enterContext(patch.object(hotkey.model, "transcribe", side_effect=feed))
        self.sinks = self.enterContext(patch.object(hotkey.playback, "sinks", return_value=({"out": 7}, "out")))
        self.recorder = self.enterContext(patch.object(hotkey.playback, "start_recorder", side_effect=recorder))
        self.copy = self.enterContext(patch.object(live, "copy_to_clipboard"))
        self.send = self.enterContext(patch.object(live, "send_keys"))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.d = daemon._Daemon()
        self.addCleanup(self.d.shutdown)

    def start(self, hold=False):
        self.d._on_key_press(SHIFT)
        self.recorder.assert_not_called()
        if hold:
            self.d._hold_fired.add(SHIFT)
            self.d._do_action(self.d._binding_for(SHIFT)["hold"], "rightshift", "hold")
        else:
            self.d._on_key_release(SHIFT)
        self.assertTrue(self.ready.wait(3))
        self.recorder.assert_called_once_with(7)
        self.assertEqual(self.feed.call_args.args[2], "ru")
        self.assertTrue(self.d.view.recording)
        self.mic.assert_not_called()

    def finished(self):
        session = self.d._live
        session.join(3)
        self.assertFalse(session.is_alive())
        self.d._reap_live()
        self.assertFalse(self.d.view.recording)
        self.assertIsNone(self.d._live)
        self.assertFalse(self.out.getvalue())
        with self.lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_whisper_toggle_only_transcribes_on_stop(self):
        self.d._binding_for(SHIFT)["toggle"] = "playback"

        def record(path):
            path.write_bytes(b"sample")
            return object()

        with (patch.object(daemon, "record_wav", side_effect=record),
              patch.object(daemon, "stop_recording"),
              patch.object(daemon, "LIVE_LANGUAGE", "ru"),
              patch.object(daemon, "MIN_RECORDING", 0),
              patch.object(daemon, "transcribe_text", return_value="ok") as decode,
              patch.object(daemon, "copy_transcript", return_value=("ok", "2 chars")) as copy):
            self.d._on_key_press(SHIFT)
            self.d._on_key_release(SHIFT)
            self.assertTrue(self.d.view.recording)
            copy.assert_not_called()
            self.d._on_key_press(SHIFT)
            self.d._on_key_release(SHIFT)
            self.assertFalse(self.d.view.recording)
            complete(self.d)
            self.d._drain_requests()
            self.assertGreater(self.d._playback_ready_at, 0)
            copy.assert_called_once()
            self.assertEqual(decode.call_args.kwargs, {"language": "ru"})
            copy.assert_called_once_with("ok", cancel=self.d._stop_event)
            self.mic.assert_not_called()
            self.send.assert_not_called()

    def test_switch_during_whisper_discards_only_stale_presses(self):
        self.d._playback_ready_at = 123.0
        event = unittest.mock.Mock(code=SHIFT)
        event.timestamp.return_value = 122.8
        self.assertTrue(self.d._playback_busy(event))
        event.code = ALT
        self.assertFalse(self.d._playback_busy(event))
        event.code = SHIFT
        event.timestamp.return_value = 123.1
        self.assertFalse(self.d._playback_busy(event))

    def test_switch_during_live_flush(self):
        session = unittest.mock.Mock()
        self.d._live = session
        self.d.view = daemon.CaptureView(1, "live")
        event = unittest.mock.Mock(code=SHIFT)
        self.assertTrue(self.d._playback_busy(event))
        session.is_alive.return_value = False
        self.assertFalse(self.d._playback_busy(event))
        self.assertFalse(self.d.view.recording)

    def test_tap_toggles_playback_and_blocks_mic(self):
        self.start()
        self.copy.assert_called_once_with("черно")
        self.d._on_key_press(ALT)
        self.d._on_key_release(ALT)
        self.mic.assert_not_called()
        self.d._on_key_press(SHIFT)
        self.d._on_key_release(SHIFT)
        self.finished()
        self.assertEqual(self.copy.call_args_list, [call("черно"), call("черновик")])
        self.send.assert_not_called()

    def test_hold_release_flushes_without_enter(self):
        self.start(hold=True)
        self.copy.assert_not_called()
        self.d._on_key_release(SHIFT)
        self.finished()
        self.copy.assert_called_once_with("черновик ")
        self.send.assert_called_once_with(enter=False)

    def test_shutdown_skips_pending_paste(self):
        self.start(hold=True)
        session = self.d._live
        self.d.shutdown()
        self.assertFalse(session.is_alive())
        self.copy.assert_not_called()
        self.send.assert_not_called()

    def test_no_default_output_never_opens_mic(self):
        self.sinks.return_value = ({}, None)
        self.d._on_key_press(SHIFT)
        self.d._on_key_release(SHIFT)
        self.assertFalse(self.d.view.recording)
        self.recorder.assert_not_called()
        self.mic.assert_not_called()

    def test_lock_blocks_live(self):
        with self.lock.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.d._do_action("live", "rightshift", "toggle")
            self.recorder.assert_not_called()
            self.assertFalse(self.d.view.recording)

    def test_model_failure_reaps_recorder(self):
        self.feed.side_effect = RuntimeError("model missing")
        self.d._do_action("live", "rightshift", "toggle")
        session = self.d._live
        self.finished()
        self.assertIsNotNone(session.proc.returncode)


if __name__ == "__main__":
    unittest.main()
