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
    def __init__(self, *, deferred=False, allow_ime=True, ime_enter=False):
        self.deferred = deferred
        self.target = None if DRY_RUN else focus()
        self.editor = None
        self.ime = None
        self.blocked = False
        self.failure_reason = None
        self.backend = "none"
        self.ime_reason = self.context_change = None
        self.last_preview = self.ime_attempt = None
        self.replacements = 0
        self.previews = self.submitted = 0
        self.submitter = None
        self.revision_ok = {kind: 0 for kind in ("initial", "append", "replace", "final")}
        self.revision_failed = {kind: 0 for kind in ("initial", "append", "replace", "final")}
        self.ime_trail = []
        self.context_cause = None
        if self.target and allow_ime and not deferred and os.getenv("SHIPBOARD_REALTIME_IME") == "1":
            try:
                self.ime = ime.connect()
            except ime.UnsafeContext:
                self.blocked = True
                self.failure_reason = "ime_unsafe_context"
                self.backend = "ime"
        if not self.blocked and not self.ime and self.target and self.target[1]:
            try:
                self.editor = Editor(self.target[1])
            except OSError:
                pass
        if self.ime:
            self.backend = "ime"
            if ime_enter and self.target[1]:
                # Pin the original accessible before any preedit. Never acquire
                # a new field after commit, even if the window is unchanged.
                try:
                    self.submitter = Editor(self.target[1])
                    self.submitter.verify("")
                except (OSError, RuntimeError):
                    if self.submitter:
                        self.submitter.close()
                        self.submitter = None
        elif self.editor:
            self.backend = "editor"
        elif self.target is None:
            self.backend = "none"
        else:
            self.backend = "unavailable"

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

    def _ime_trail(self, code):
        if self.ime is not None:
            self.ime._trail(code)

    def _record_revision(self, kind, result):
        if result == "ok":
            self.revision_ok[kind] += 1
        elif result != "cancel":
            self.revision_failed[kind] += 1
        self._ime_trail(f"rev_{kind}_{result}")

    @staticmethod
    def _revision_counts(counts):
        return "I{}A{}R{}F{}".format(
            counts["initial"], counts["append"], counts["replace"], counts["final"])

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
            self.submitted += 1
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
            self.context_change = self.ime.context_change
            self.context_cause = self.ime.last_cause
            # Preserve reason and bounded event trail for post-close diagnostics.
            if self.ime.reason:
                self.ime_reason = self.ime.reason
                if not self.failure_reason:
                    self.failure_reason = f"ime:{self.ime.reason}"
            self.ime.close()
            trail = getattr(self.ime, "trail", [])
            self.ime_trail = list(trail) if isinstance(trail, list) else []
            self.ime = None
        if self.submitter:
            self.submitter.close()
            self.submitter = None
        if self.editor:
            self.editor.close()
            self.editor = None

    def _fail(self, reason):
        if self.failure_reason is None:
            self.failure_reason = reason
        self.blocked = True

    def diagnostics(self):
        parts = [f"backend={self.backend}", f"submitted={self.submitted}", f"previews={self.previews}"]
        reason = self.ime_reason or (self.ime.reason if self.ime else None)
        if reason:
            parts.append(f"ime_reason={reason}")
        if self.context_change:
            parts.append(f"change={self.context_change}")
        cause = self.context_cause
        if cause is None and self.ime is not None:
            live_cause = getattr(self.ime, "last_cause", None)
            cause = live_cause if isinstance(live_cause, str) else None
        if cause and (self.context_change or self.blocked):
            parts.append(f"ctx_cause={cause}")
        if self.last_preview:
            parts.extend((f"last_preview={self.last_preview}", f"replacements={self.replacements}"))
        if self.backend == "ime":
            parts.append(f"rev_ok={self._revision_counts(self.revision_ok)}")
            if any(self.revision_failed.values()):
                parts.append(f"rev_fail={self._revision_counts(self.revision_failed)}")
        if self.blocked and self.ime_attempt:
            parts.append(f"attempt={self.ime_attempt}")
        trail = self.ime_trail
        if not trail and self.ime is not None:
            live_trail = getattr(self.ime, "trail", [])
            if isinstance(live_trail, list):
                trail = live_trail
        if trail:
            parts.append("trail=" + ",".join(str(code) for code in trail[-24:]))
        if self.failure_reason:
            parts.append(f"failure={self.failure_reason}")
        if self.blocked:
            parts.append("blocked=1")
        if self.deferred:
            parts.append("deferred=1")
        return " ".join(parts)

    def render(self, text, enter=False, *, final=False):
        if DRY_RUN or self.blocked or self.cancel.is_set():
            return False
        try:
            if not (self.editor or self.ime):
                self._fail("no_backend")
                self._mark("unverified")
                return False
            revision_kind = None
            if self.ime:
                if final:
                    revision_kind = "final"
                elif not self.previews:
                    revision_kind = "initial"
                else:
                    revision_kind = "append" if text.startswith(self.written) else "replace"
                self.ime_attempt = revision_kind
            current = focus()
            if current != self.target:
                if self.ime:
                    self.ime._note("focus_mismatch")
                    self.ime.changed = True
                    self._record_revision(revision_kind, "focus")
                self._fail("focus_mismatch")
                self._mark("unverified")
                return False
            if self.cancel.is_set() or (self.closed and not final):
                if self.ime:
                    self._record_revision(revision_kind, "cancel")
                return False
            if self.ime:
                self._mark("commit" if final else "preedit")
                if final and enter and self.submitter:
                    # An accessible may already expose the preedit as text.
                    # Require a transition from the original range, otherwise
                    # keep IME delivery but leave submission to the user.
                    try:
                        self.submitter.verify("")
                    except (OSError, RuntimeError):
                        self.submitter.close()
                        self.submitter = None
                self._ime_trail(f"req_{revision_kind}")
                try:
                    updated = self.ime.update(
                        text, final, verify_final=bool(final and enter and self.submitter),
                        cancelled=lambda: self.cancel.is_set() or (self.closed and not final))
                except OSError as exc:
                    detail = self.ime.reason or type(exc).__name__
                    self._fail(f"ime:{detail}")
                    self._record_revision(revision_kind, "fail")
                    self._mark("output_error")
                    return False
                if not updated:
                    self._record_revision(revision_kind, "cancel")
                    return False
                self.written = text
                if not final:
                    self.last_preview = revision_kind
                    self.replacements += revision_kind == "replace"
                    self.previews += 1
                self._record_revision(revision_kind, "ok")
                self.ime_attempt = None
                self._mark("rendered")
                if not enter:
                    return True
                if not final or not text or not self.submitter or self.cancel.is_set():
                    return False
                # A Wayland round trip acknowledges requests, not application
                # edits. Require the exact insertion and caret on the pinned
                # field. Drain any context loss during the accessibility read.
                self.submitter.verify(text)
                self.ime.sync()
                if self.ime.lost or self.ime.sensitive or self.ime.changed:
                    self._fail("ime_context_before_enter")
                    return False
                editor = self.submitter
            else:
                editor = self.editor
                self._mark("replace_range")
                editor.replace(self.written, text)
                self.written = text
                self._mark("rendered")
            if enter:
                if focus() != self.target or self.cancel.is_set():
                    if not self.cancel.is_set():
                        self._fail("focus_mismatch_before_enter")
                    return False
                # Range checks the same field again immediately before Activate.
                editor.enter(text)
            return True
        except Exception as exc:
            if self.ime and self.ime_attempt:
                self._record_revision(self.ime_attempt, "fail")
            self._fail(f"{'ime' if self.ime else 'editor'}:{type(exc).__name__}")
            self._mark("output_error")
            return False

    def preview(self, draft):
        text = clean(draft)
        if not self.closed and text != self.written:
            self.render(text)

    def finish(self, text, enter):
        with self.condition:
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
