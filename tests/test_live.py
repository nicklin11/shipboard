"""Playback-only capture, incremental output and offline model caching."""

import fcntl
import hashlib
import io
import json
import signal
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import live
from shipboard.live import model, playback


def graph():
    nodes = [
        {"type": "PipeWire:Interface:Node",
         "info": {"props": {"media.class": kind, "node.name": name, "object.serial": serial}}}
        for kind, name, serial in [
            ("Audio/Source", "mic", 9),
            ("Audio/Sink", "speakers", 11),
            ("Audio/Sink", "headphones", 12),
        ]
    ]
    nodes.append({
        "type": "PipeWire:Interface:Metadata", "props": {"metadata.name": "default"},
        "metadata": [{"key": "default.audio.sink", "subject": 0, "value": {"name": "speakers"}}],
    })
    return nodes


class LiveTests(unittest.TestCase):
    def run_destination(self, *args):
        def transcribe(audio, recognizer, language, update):
            update("Hel", False)
            update("Hello", False)
            update("Hello\r\nworld", True)
            update("", True)
            update("-мир\x1b\x03!", True)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(live, "LOCK_PATH", Path(tmp) / "lock"),
              patch.object(playback, "sinks", return_value=({"speaker": 1}, "speaker")),
              patch.object(playback, "capture", side_effect=lambda serial, consume: consume(None)),
              patch.object(model, "load_recognizer"),
              patch.object(model, "transcribe", transcribe),
              redirect_stdout(io.StringIO()) as out,
              redirect_stderr(io.StringIO()) as err):
            rc = live.live_main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def test_paste_only_final_phrases_with_no_enter(self):
        events = Mock()
        with (patch.object(live, "copy_to_clipboard", events.copy),
              patch.object(live, "send_keys", events.keys)):
            rc, out, _ = self.run_destination("--paste")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "Hello world\n-мир !\n")
        self.assertEqual(events.mock_calls, [
            call.copy("Hello world "), call.keys(enter=False),
            call.copy("-мир ! "), call.keys(enter=False),
        ])

    def test_herdr_uses_only_literal_pane_input(self):
        with (patch.object(live, "copy_to_clipboard") as copy,
              patch.object(live, "send_keys") as keys,
              patch.object(live, "open_lock") as lock,
              patch.object(subprocess, "run", return_value=Mock(returncode=0)) as run):
            rc, _, _ = self.run_destination("--herdr", "w1:p2")
        self.assertEqual(rc, 0)
        self.assertEqual([c.args[0] for c in run.call_args_list], [
            ["herdr", "pane", "get", "w1:p2"],
            ["herdr", "pane", "send-text", "w1:p2", "--", "Hello world "],
            ["herdr", "pane", "send-text", "w1:p2", "--", "-мир ! "],
        ])
        copy.assert_not_called()
        keys.assert_not_called()
        lock.assert_not_called()

    def test_herdr_failure_never_falls_back_or_retries(self):
        with (patch.object(live, "copy_to_clipboard") as copy,
              patch.object(live, "send_keys") as keys,
              patch.object(subprocess, "run", return_value=Mock(returncode=1)) as run):
            rc, out, _ = self.run_destination("--herdr", "w1:p2")
            self.assertEqual((rc, out, run.call_count), (1, "", 1))
            run.reset_mock()
            run.side_effect = [Mock(returncode=0), subprocess.TimeoutExpired(["Hello world"], 5)]
            rc, _, err = self.run_destination("--herdr", "w1:p2")
            self.assertEqual((rc, run.call_count), (1, 2))
            self.assertNotIn("Hello world", err)
        copy.assert_not_called()
        keys.assert_not_called()

    def test_destinations_exclusive_and_dry_run(self):
        for args in (["--paste", "--herdr", "w1:p2"], ["--no-copy", "--paste"]):
            with self.assertRaises(SystemExit) as exc:
                self.run_destination(*args)
            self.assertEqual(exc.exception.code, 2)
        with (patch.object(live, "DRY_RUN", True),
              patch.object(live, "copy_to_clipboard") as copy,
              patch.object(live, "send_keys") as keys):
            self.assertEqual(self.run_destination("--paste")[0], 0)
        copy.assert_not_called()
        keys.assert_not_called()

    @patch.object(model, "load_recognizer")
    @patch.object(playback.subprocess, "check_output")
    def test_reject_sources_and_missing_default(self, dump, load):
        dump.return_value = json.dumps(graph())
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(live.live_main(["--list-sinks"]), 0)
        self.assertEqual(out.getvalue().splitlines(), ["* speakers", "  headphones"])
        for name in ("mic", "9", "missing", ""):
            self.assertEqual(live.live_main(["--sink", name]), 1)
        dump.return_value = json.dumps(graph()[:-1])
        self.assertEqual(live.live_main([]), 1)
        load.assert_not_called()

    def test_transcript_replaces_partials_and_flushes(self):
        copies = []
        with (patch.object(live, "copy_to_clipboard", copies.append),
              patch.object(live.time, "monotonic", return_value=5.0),
              redirect_stdout(io.StringIO()) as out):
            transcript = live.Transcript(copy=True)
            transcript.update("", True)
            transcript.update("Hel", False)
            transcript.update("Hell", False)
            transcript.update("Hello", True)
            transcript.update("мир", True)
            transcript.update("", True)
        self.assertEqual(copies, ["Hel", "Hello", "Hello мир"])
        self.assertEqual(out.getvalue(), "Hello\nмир\n")

    def test_lock_and_stdout_only(self):
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(live, "LOCK_PATH", Path(tmp) / "lock"),
              live.LOCK_PATH.open("w") as lock,
              patch.object(live, "copy_to_clipboard") as copy,
              patch.object(model, "load_recognizer"),
              patch.object(model, "transcribe", lambda audio, r, lang, update: update(lang, True)),
              patch.object(playback.subprocess, "check_output", return_value=json.dumps(graph())),
              patch.object(playback, "capture", side_effect=lambda serial, consume: consume(None)) as capture,
              redirect_stdout(io.StringIO()) as out):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(live.live_main([]), 1)
            capture.assert_not_called()
            self.assertEqual(live.live_main(["--no-copy", "--sink", "headphones", "--language", "ru"]), 0)
        copy.assert_not_called()
        self.assertEqual(capture.call_args.args[0], 12)
        self.assertEqual(out.getvalue(), "ru\n")

    @patch.object(playback.subprocess, "Popen")
    def test_capture_pinned_to_monitor_and_stopped(self, popen):
        original = signal.getsignal(signal.SIGINT)
        playback.capture(123, lambda audio: signal.getsignal(signal.SIGINT)(signal.SIGINT, None))
        command = popen.call_args.args[0]
        self.assertIn("--target=123", command)
        for setting in ("stream.capture.sink", "node.dont-fallback", "node.dont-reconnect"):
            self.assertIn(setting + "=true", " ".join(command))
        popen.return_value.__enter__.return_value.terminate.assert_called_once()
        self.assertEqual(signal.getsignal(signal.SIGINT), original)
        with self.assertRaisesRegex(RuntimeError, "ended unexpectedly"):
            playback.capture(123, lambda audio: None)

    def test_decodes_before_eof_and_flushes_last_words(self):
        recognizer = Mock()
        recognizer.is_ready.side_effect = [True, False, True, False, True, False]
        recognizer.is_endpoint.side_effect = [False, True, False]
        recognizer.get_result.side_effect = ["a", "abc", "def", "def"]
        stream = recognizer.create_stream.return_value
        updates = []

        def chunks():
            yield bytes(2560)
            self.assertEqual(updates, [("a", False)])
            yield bytes(2560)
            self.assertEqual(updates[-1], ("abc", True))
            yield b""

        audio = Mock()
        audio.read.side_effect = chunks()
        with patch.dict(sys.modules, numpy=MagicMock()):
            model.transcribe(audio, recognizer, "en", lambda *args: updates.append(args))
        stream.set_option.assert_any_call("language", "en")
        recognizer.reset.assert_called_once_with(stream)
        stream.input_finished.assert_called_once()
        self.assertEqual(updates[-1], ("def", True))

    def test_model_integrity_and_offline_reuse(self):
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:bz2") as tar:
            for name in (*model.FILES, "../extra"):
                entry = tarfile.TarInfo(f"{model.MODEL}/{name}")
                entry.size = 3
                tar.addfile(entry, io.BytesIO(b"abc"))
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict("os.environ", XDG_DATA_HOME=tmp),
              patch.object(model, "urlopen", side_effect=lambda *a, **k: io.BytesIO(payload.getvalue())) as get):
            with self.assertRaisesRegex(RuntimeError, "checksum"):
                model.model_dir()
            with patch.object(model, "SHA256", hashlib.sha256(payload.getvalue()).hexdigest()):
                dest = model.model_dir()
            self.assertEqual({p.name for p in dest.iterdir()}, set(model.FILES))
            self.assertFalse(list(Path(tmp).rglob("extra")))
            self.assertEqual(model.model_dir(), dest)
            self.assertEqual(get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
