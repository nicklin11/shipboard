"""One playback session, stopped by the daemon's existing key state machine."""

from __future__ import annotations

import fcntl
import threading
from contextlib import suppress

from ..actions import _notify
from ..config import LIVE_ENGINE, LIVE_LANGUAGE, LOCK_PATH
from ..locks import open_lock
from ..logstate import _write_state
from . import Transcript, _paste, check_paste_combo, model, playback


class LiveSession(threading.Thread):
    def __init__(self, paste: bool):
        super().__init__(name="shipboard-live", daemon=True)
        if paste:
            check_paste_combo()
        self.transcript = Transcript(copy=not paste, deliver=_paste if paste else None,
                                     display=False)
        self.stopping = threading.Event()
        self.cancelled = threading.Event()

    def start(self):
        outputs, default = playback.sinks()
        if default not in outputs:
            raise RuntimeError("No default PipeWire playback output")
        self.lock = open_lock(LOCK_PATH)
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Start capturing immediately. Buffer the first seconds while the
            # worker loads the model, even if the user releases the key early.
            self.proc = playback.start_recorder(outputs[default])
            try:
                with suppress(OSError):
                    fcntl.fcntl(self.proc.stdout, fcntl.F_SETPIPE_SZ, 512 * 1024)
                super().start()
            except BaseException:
                self.proc.kill()
                self.proc.wait()
                self.proc.stdout.close()
                raise
        except BaseException:
            self.lock.close()
            raise

    def stop(self, *, cancel=False):
        if cancel:
            self.cancelled.set()
        if not self.stopping.is_set():
            self.stopping.set()
            self.proc.terminate()

    def run(self):
        def update(text, final):
            if not self.cancelled.is_set():
                self.transcript.update(text, final)

        with self.lock, self.proc:
            try:
                destination = "clipboard" if self.transcript.copy else "focused window"
                _write_state(state="live")
                _notify("shipboard", f"Playback → {destination} ({LIVE_LANGUAGE})")
                model.stream_audio(self.proc.stdout, LIVE_LANGUAGE, update, LIVE_ENGINE)
                if not self.stopping.is_set():
                    raise RuntimeError("Playback output disconnected")
                _write_state(state="idle")
                if not self.cancelled.is_set():
                    _notify("shipboard", "Playback transcription stopped")
            except Exception as exc:
                _write_state(state="error")
                _notify("shipboard", f"Playback transcription failed: {exc}")
            finally:
                if self.proc.poll() is None:
                    self.proc.kill()
