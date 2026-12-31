"""Reconcile microphone drafts only inside a verified editable range."""
import json
import os
import subprocess
import threading

from . import ime
from .actions import copy_to_clipboard, normalize_text
from .config import DRY_RUN
from .editable import Editor
from .stt import _strip_credits


def focus():
    if os.getenv("UMBRIEL_SOCKET"):
        # Never use a stale socket from a nested compositor.
        if os.getenv("NIRI_SOCKET"):
            return None
        try:
            window = json.loads(subprocess.check_output(
                ["umbriel", "focused-window", "--json"], timeout=0.4,
                stderr=subprocess.DEVNULL))
            if (isinstance(window, dict) and window.get("focused") is True
                    and window.get("xwayland") is False
                    and isinstance(window.get("id"), str) and window["id"]
                    and type(window.get("pid")) is int and window["pid"] > 0):
                # Keep PID in the focus identity, but disable AT-SPI fallback.
                return (window["id"], window["pid"]), None
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return None
    if not os.getenv("NIRI_SOCKET"):
        return None
    try:
        window = json.loads(subprocess.check_output(
            ["niri", "msg", "-j", "focused-window"], timeout=0.4))
        if window:
            return window["id"], window["pid"]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return None


def clean(text):
    return normalize_text(" ".join("".join(
        c if c.isprintable() or c == "\u200d" else " " for c in _strip_credits(text)).split()))


class Output:
    def __init__(self, *, deferred=False, allow_ime=True):
        self.deferred = deferred
        self.target = None if DRY_RUN else focus()
        self.editor = None
        self.ime = None
        self.blocked = False
        # Submit-enabled PTT needs the same verified AT-SPI field from the
        # first draft through Activate. Wayland only supports committing text.
        if self.target and allow_ime and not deferred and os.getenv("SHIPBOARD_REALTIME_IME") == "1":
            try:
                self.ime = ime.connect()
            except ime.UnsafeContext:
                self.blocked = True
        if not self.blocked and not self.ime and self.target and self.target[1]:
            try:
                self.editor = Editor(self.target[1])
            except OSError:
                pass
        self.finished = False
        self.cancel = threading.Event()
        self.written = ""
        self.condition = threading.Condition()
        self.pending = None
        self.worker = None
        self.closed = False

        self.timing = None
        self.pending_seq = self.seq = 0

    def _mark(self, stage):
        if self.timing:
            self.timing.mark(stage, self.seq)

    def submit(self, draft, seq=0):
        # A slow editor must never block the native decoder or its PCM queue.
        with self.condition:
            if self.closed:
                if self.timing:
                    self.timing.mark("skip_closed", seq)
                return
            if self.timing:
                if self.pending is not None:
                    self.timing.mark("coalesced", self.pending_seq)
                self.timing.mark("submitted", seq)
            self.pending_seq = seq
            self.pending = draft
            if self.worker is None:
                self.worker = threading.Thread(target=self._run, daemon=True,
                                               name="shipboard-preview")
                self.worker.start()
            self.condition.notify()

    def activate(self):
        with self.condition:
            self.deferred = False
            self.condition.notify()

    def _run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or (not self.deferred and self.pending is not None))
                if self.closed:
                    return
                self.seq = self.pending_seq
                draft, self.pending = self.pending, None
            self._mark("preview")
            self.preview(draft)

    def seal(self):
        with self.condition:
            if self.timing and not self.closed and self.pending is not None:
                self.timing.mark("skip_closing", self.pending_seq)
            self.closed = True
            self.condition.notify()

    def close(self):
        self.seal()
        if self.worker:
            self.worker.join()
        if self.ime:
            self.ime.close()
            self.ime = None
        if self.editor:
            self.editor.close()
            self.editor = None

    def render(self, text, enter=False, *, final=False):
        if DRY_RUN or self.blocked or self.cancel.is_set():
            return False
        try:
            if not (self.editor or self.ime) or focus() != self.target:
                self._mark("unverified")
                self.blocked = True
                return False
            if self.cancel.is_set() or (self.closed and not final):
                return False
            if self.ime:
                self._mark("commit" if final else "preedit")
                if not self.ime.update(text, final, cancelled=lambda: (
                        self.cancel.is_set() or (self.closed and not final))):
                    return False
                self.written = text
                self._mark("rendered")
                return not enter  # No field-scoped Activate in input-method-v2.
            self._mark("replace_range")
            self.editor.replace(self.written, text)
            self.written = text
            self._mark("rendered")
            if enter:
                if focus() != self.target or self.cancel.is_set():
                    return False
                self.editor.enter(text)
            return True
        except Exception:
            self._mark("output_error")
            self.blocked = True
            return False

    def preview(self, draft):
        text = clean(draft)
        if not self.closed and text != self.written:
            self.render(text)

    def finish(self, text, enter):
        if self.finished:
            return False
        self.finished = True
        self._mark("drain")
        self.seal()
        if self.worker:
            self.worker.join()
        self.seq = 0
        self._mark("final")
        try:
            text = clean(text)
            if not text:
                raise RuntimeError("Nothing recognized")
            if not DRY_RUN and not self.cancel.is_set():
                self._mark("final_copy")
                copy_to_clipboard(text)
                self._mark("final_copied")
            return self.render(text, enter, final=True)
        finally:
            self.close()
