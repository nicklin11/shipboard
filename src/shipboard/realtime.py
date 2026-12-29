"""Append stable microphone prefixes, with no destructive draft rewrites."""
import json
import os
import subprocess
import time
import threading

from .actions import copy_to_clipboard, normalize_text, send_keys
from .config import DRY_RUN
from .live import check_paste_combo
from .stt import _strip_credits


def focus():
    if not os.getenv("NIRI_SOCKET"):
        return None  # Same focused-window semantics as live --paste.
    try:
        window = json.loads(subprocess.check_output(
            ["niri", "msg", "-j", "focused-window"], timeout=0.4))
        if window:
            return window["id"]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    raise RuntimeError("Cannot verify focused window")


def clean(text):
    return normalize_text(" ".join("".join(
        c if c.isprintable() else " " for c in _strip_credits(text)).split()))


class Output:
    def __init__(self, *, deferred=False):
        self.deferred = deferred
        check_paste_combo()
        self.target = focus()
        self.previous = ""
        self.written = ""
        self.blocked = False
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
        # A slow clipboard must never block the native decoder or its PCM queue.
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

    def close(self):
        with self.condition:
            if self.timing and not self.closed and self.pending is not None:
                self.timing.mark("skip_closing", self.pending_seq)
            self.closed = True
            self.condition.notify()
        if self.worker:
            self.worker.join()

    def append(self, text, enter):
        if self.blocked or DRY_RUN:
            self._mark("blocked" if self.blocked else "dry_run")
            return False
        if not text.startswith(self.written):
            self._mark("prefix_mismatch")
            # A temporary revision may settle back on the pasted prefix.
            return False
        suffix = text[len(self.written):]
        if not suffix:
            self._mark("unchanged")
            return False
        try:
            if focus() != self.target:
                self._mark("focus_changed")
                self.blocked = True
                return False
            self._mark("copy")
            copy_to_clipboard(suffix)
            self._mark("copied")
            if focus() != self.target:
                self._mark("focus_changed")
                self.blocked = True
                return False
            self._mark("paste")
            send_keys(enter=enter)
            self._mark("injected")
            self.written = text
            return True
        except Exception:
            self._mark("output_error")
            # Delivery may already have happened. Never retry an uncertain paste.
            self.blocked = True
            return False

    def preview(self, draft):
        # Wait for agreement across updates and keep the mutable tail for finalization.
        text = clean(draft)
        common = os.path.commonprefix((self.previous, text))
        # Show the first few words promptly, then allow for longer revisions.
        count = len(common.split())
        tail = min(6, max(2, count - 3))
        if count > tail:
            stable = common.rsplit(" ", tail)[0].rstrip(".,!?:;…")
            if len(stable) > len(self.written):
                self.append(stable, False)
            else:
                self._mark("no_growth")
        else:
            self._mark("withheld")
        self.previous = text

    def finish(self, text, enter):
        if self.timing:
            self.timing.mark("drain")
        self.close()
        self.seq = 0
        self._mark("final")
        text = clean(text)
        if not text:
            raise RuntimeError("Nothing recognized")
        sent = self.append(text, enter)
        if sent:
            time.sleep(0.1)  # let the application read the last clipboard fragment
        if not DRY_RUN:
            self._mark("final_copy")
            copy_to_clipboard(text)
            self._mark("final_copied")
        return sent
