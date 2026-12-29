"""Daemon: evdev device watch, record cycle, key press/release machine."""

from __future__ import annotations

import array
import fcntl
import math
import os
import queue
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO
from uuid import uuid4

from .actions import _notify, send_keys
from .audio import start_recording, stop_recording
from .failed import save_failed
from .lifecycle import CaptureView, Paste, Stop, WakeStart
from .locks import open_lock
from .live.hotkey import LiveSession
from .live.playback import record_wav
from .config import (BOTH_SEND_ENTER, CHANNELS, KEEP_AUDIO_DIR,
                     KEY_BINDINGS, KEY_DEBOUNCE, LIVE_LANGUAGE, LOCK_PATH, STOP_GUARD, MAX_HOLD, MIN_RECORDING,
                     RATE, RECORD_TARGET, SEND_ENTER, TAP_START_GRACE,
                     TAP_STOP_SILENCE, WAKEWORD_ENABLED,
                     _HOLD_THRESHOLD_DEFAULT)
from .keys import _key_code, _key_label
from .logstate import _log, _write_state
from .stt import ClipboardError, _transcribe_copy
from .silence import SilenceTimer
from .vad import new_vad
from . import ns as _ns
from .wake import _WAKE_SILENCE_RMS, _wake_listen

_RESCAN_INTERVAL = 3.0  # seconds between looks for newly (re)attached keyboards


def _watch_devices(exclude: frozenset[str] | set[str] = frozenset()):
    """Open every input device that reports one of the bound keys.

    `exclude` is the set of device paths already open (a rescan must not open
    them twice). Devices that were opened to probe but don't match are closed
    so a rescan every few seconds doesn't leak file descriptors.
    """
    import evdev

    wanted = {_key_code(b["key"]) for b in KEY_BINDINGS if b.get("key")}
    if not wanted:
        return []
    devices = []
    for path in evdev.list_devices():
        if path in exclude:
            continue
        dev = None
        try:
            dev = evdev.InputDevice(path)
            caps = dev.capabilities(verbose=False)
            keys = caps.get(evdev.ecodes.EV_KEY, [])
            if keys and wanted & set(keys):
                devices.append(dev)
                continue
        except Exception:
            pass
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass
    return devices


def _still_pressed(devices, code: int) -> bool:
    """Check kernel state before firing a hold. Key-up may still be queued."""
    for dev in devices:
        try:
            if code in dev.active_keys():
                return True
        except (OSError, ValueError):
            continue  # unplugged while waiting for the threshold
    return False


def _input_access_issue() -> str:
    """Diagnose why key triggers aren't readable from /dev/input.

    Empty string = access is fine (keys simply aren't mapped on any device).
    Otherwise a short, actionable hint (e.g. user not in the `input` group),
    so the otherwise-silent "keys not found" becomes debuggable.
    """
    import evdev
    import glob
    import grp
    import os

    # Scan ALL input nodes (glob, not evdev.list_devices, which only returns
    # nodes this process can already open) so an unreadable keyboard is seen.
    paths = sorted(glob.glob("/dev/input/event*"))
    if not paths:
        return ""  # no input devices at all
    forbidden = False
    for p in paths:
        try:
            dev = evdev.InputDevice(p)
            try:
                dev.close()
            except Exception:
                pass
        except PermissionError:
            forbidden = True
            break
        except OSError:
            continue
    if not forbidden:
        return ""  # all devices openable; keys just not mapped on any
    gname = "input"
    try:
        gid = os.stat("/dev/input/event0").st_gid
        gname = grp.getgrgid(gid).gr_name
    except Exception:
        pass
    mine = {grp.getgrgid(g).gr_name for g in os.getgroups()}
    if gname in mine:
        return (f"keys off: /dev/input unreadable despite being in group "
                f"'{gname}' (session needs log out/in or a udev rule)")
    # Don't steer people into `input`: it hands every program a keylogger.
    return ("keys off: /dev/input not readable — install the key relay: "
            "sudo contrib/key-relay/install.sh --keys <your keys> "
            f"(joining '{gname}' also works but lets any program read all typing)")


def run_record_cycle(autosend: bool, seconds: float = 0.0) -> int:
    """Record -> transcribe -> copy; auto-send if autosend. Returns exit code."""
    # one-shot wait: first binding with hold/record
    first_hold_key = None
    for b in KEY_BINDINGS:
        if b.get("hold") in ("record","record_send"):
            first_hold_key = b["key"]
            break
    if not first_hold_key and KEY_BINDINGS:
        # fallback: any key with tap/record
        for b in KEY_BINDINGS:
            if b.get("tap") in ("record","record_send") or b.get("toggle") in ("record","record_send"):
                first_hold_key = b["key"]
                break
    tmp_dir = Path(tempfile.mkdtemp(prefix="shipboard-"))
    try:
        wav_path = tmp_dir / "rec.wav"
        mode_word = "hold"
        label = _key_label(first_hold_key) if first_hold_key else "key"
        _notify(
            "shipboard",
            f"Recording... ({mode_word} {label})"
            + (" — release: will paste and send" if autosend else ""),
        )
        proc = start_recording(wav_path)
        t0 = time.monotonic()
        if seconds > 0:
            time.sleep(seconds)
        elif first_hold_key:
            import evdev

            deadline = time.monotonic() + MAX_HOLD
            live = _watch_devices()
            held = False
            code = _key_code(first_hold_key)
            while time.monotonic() < deadline:
                if not live:
                    break
                r, _, _ = select.select(live, [], [], 0.1)
                for dev in r:
                    try:
                        for event in dev.read():
                            if (
                                event.type == evdev.ecodes.EV_KEY
                                and event.code == code
                                and event.value == 0  # release
                            ):
                                held = True
                                break
                    except (OSError, ValueError):
                        live.remove(dev)
                if held:
                    break
        stop_recording(proc)
        duration = time.monotonic() - t0
        if duration < MIN_RECORDING:
            _notify("shipboard", "Recording too short")
            return 0
        if not wav_path.is_file() or wav_path.stat().st_size == 0:
            _notify("shipboard", "Error: empty recording file")
            return 1
        try:
            text, preview = _transcribe_copy(wav_path)
        except RuntimeError as exc:
            print(f"shipboard: {exc}", file=sys.stderr)
            _notify("shipboard", str(exc))
            return 1
        if autosend:
            try:
                send_keys(enter=BOTH_SEND_ENTER)
            except Exception as exc:
                _notify("shipboard", f"Copied, but not sent: {exc}")
                return 1
            _notify("shipboard", f"Sent: {preview}")
        else:
            _notify("shipboard", f"Copied: {preview}")
        return 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# --------------------------------------------------------------------------
# Daemon
# --------------------------------------------------------------------------
def _rms_s16(raw: bytes) -> float:
    """RMS of native-endian signed 16-bit PCM, normalised to 0..1 (stdlib only:
    the tap/toggle silence watcher must not depend on numpy)."""
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) // 2 * 2])
    if not samples:
        return 0.0
    return math.sqrt(sum(x * x for x in samples) / len(samples)) / 32768.0


@dataclass(frozen=True)
class _Recording:
    trigger: str
    mode: str
    key: str | None
    autosend: bool
    started: float
    proc: subprocess.Popen
    directory: Path
    lock: IO
    id: str

    def trace(self, event: str) -> None:
        elapsed = time.monotonic() - self.started
        _log(f"session={self.id} trigger={self.trigger} mode={self.mode} "
             f"elapsed={elapsed:.3f} {event}")


class _Daemon:
    def __init__(self) -> None:
        self._session: _Recording | None = None
        self._closing = False
        self._stop_event = threading.Event()
        self._live: LiveSession | None = None
        self._playback_ready_at = 0.0
        # Only the loop mutates lifecycle fields. Readers take one immutable
        # snapshot and echo its generation, even for an idle wake detection.
        self.view = CaptureView()
        self.requests: queue.SimpleQueue[WakeStart | Stop | Paste] = queue.SimpleQueue()
        self._io = ThreadPoolExecutor(max_workers=1, thread_name_prefix="record-io")
        self._notices = ThreadPoolExecutor(max_workers=1, thread_name_prefix="notice")
        self._processing: Future[str] | None = None
        self.exit_requested = False
        self._readers: list[threading.Thread] = []
        # key->behaviour state
        self._key_down: dict[int, float] = {}  # code -> down_time
        self._hold_fired: set[int] = set()  # codes where hold threshold already fired
        self._pending_hold: dict[int, float] = {}  # code -> deadline
        self._last_key_event: dict[int, float] = {}  # code -> last accepted press/release
        self._ignored_down: set[int] = set()  # presses swallowed by debounce
        # quick map code -> binding
        self._code_to_bind: dict[int, dict] = {}
        for b in KEY_BINDINGS:
            try:
                c = _key_code(b["key"])
                self._code_to_bind[c] = b
            except SystemExit:
                pass

    def _notice(self, message: str) -> None:
        self._notices.submit(self._show_notice, message)

    @staticmethod
    def _show_notice(message: str) -> None:
        try:
            _notify("shipboard", message)
        except Exception as exc:
            _log(f"notification failed: {type(exc).__name__}")

    def _binding_for(self, code: int) -> dict | None:
        return self._code_to_bind.get(code)

    def _start_record(self, key: str | None = None, mode: str | None = None,
                      notify_label: str | None = None, *, playback: bool = False,
                      wake: bool = False, autosend: bool = False) -> bool:
        if self.view.busy or self._closing:
            return False
        # Acquire lock + tmp dir + recorder as one unit: on ANY failure
        # (foreign-owned lock file, forced-but-missing backend, no pw-record)
        # release what was taken and report, instead of leaking the flock/tmp
        # dir and propagating out of run() into a systemd crash loop.
        lock_fh = None
        tmp_dir: Path | None = None
        try:
            lock_fh = open_lock(LOCK_PATH)
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                lock_fh.close()
                lock_fh = None
                return False
            tmp_dir = Path(tempfile.mkdtemp(prefix="shipboard-"))
            wav = tmp_dir / "rec.wav"
            proc = record_wav(wav) if playback else start_recording(wav)
        except Exception as exc:
            _log(f"record start failed: {type(exc).__name__}")
            if lock_fh is not None:
                try:
                    lock_fh.close()
                except OSError:
                    pass
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            self._notice(f"Cannot start recording: {exc}")
            return False

        trigger = "wake" if wake else "playback" if playback else "key"
        session = _Recording(trigger, mode or ("record_send" if autosend else "record"),
                             key, autosend, time.monotonic(), proc, tmp_dir, lock_fh, uuid4().hex)
        self._session = session
        generation = self.view.generation + 1
        self.view = CaptureView(generation, "recording", trigger, session.started, key, mode)
        session.trace("start")
        _write_state(state="recording", trigger=mode if trigger == "key" else trigger,
                     started=session.started, generation=generation)
        label = notify_label or (_key_label(key) if key else "wake word")
        self._notice(f"Recording... ({session.mode} {label})")
        return True

    def _start_live(self, key: str, mode: str, paste: bool) -> None:
        if self.view.busy or self._closing:
            return
        try:
            session = LiveSession(paste)
            session.start()
        except BlockingIOError:
            self._notice("Another recording is in progress")
            return
        except Exception as exc:
            self._notice(f"Cannot start playback transcription: {exc}")
            return
        self._live = session
        self.view = CaptureView(self.view.generation + 1, "live", "playback",
                                time.monotonic(), key, mode)

    def _reap_live(self) -> None:
        # Keep the cycle occupied until the final words have been delivered.
        if self._live is not None and not self._live.is_alive():
            self._live = None
            self.view = CaptureView(self.view.generation)

    def _drain_requests(self) -> None:
        self._reap_processing()
        while not self._closing:
            try:
                event = self.requests.get_nowait()
            except queue.Empty:
                return
            if event.generation != self.view.generation:
                continue
            if isinstance(event, Stop):
                self._finish_record(generation=event.generation, reason=event.reason)
            elif not self.view.busy:
                if isinstance(event, WakeStart):
                    self._start_record(wake=True, autosend=event.autosend)
                elif isinstance(event, Paste):
                    self._io.submit(self._paste, event.enter)

    def _take_record(self) -> _Recording | None:
        session, self._session = self._session, None
        if session is not None:
            # A release still pending when silence/timeout wins belongs
            # to this cycle. It must not become a fresh tap after delivery.
            for code in list(self._key_down):
                bind = self._binding_for(code)
                if bind and bind["key"] == session.key:
                    self._key_down.pop(code)
                    self._pending_hold.pop(code, None)
                    self._hold_fired.discard(code)
                    self._ignored_down.add(code)
            self.view = replace(self.view, phase="processing")
        return session

    def _finish_record(self, *, generation=None, reason=None, autosend=False) -> None:
        if generation is not None and generation != self.view.generation:
            return
        if self._live is not None:
            self._live.stop()
            return
        session = self._take_record()
        if session is None:
            return
        duration = time.monotonic() - session.started
        # Exactly one outstanding recording future. Its identity pins the result until
        # the loop reaps it. No new capture can overlap processing or delivery.
        try:
            self._processing = self._io.submit(self._process, session, duration, reason, autosend)
        except Exception:
            self._cancel(session)
            self.view = CaptureView(self.view.generation)
            _write_state(state="error")
            raise
        _write_state(state="processing")

    def _reap_processing(self) -> None:
        future = self._processing
        if future is None or not future.done():
            return
        self._processing = None
        if self.view.trigger == "playback":
            # evdev uses CLOCK_REALTIME. Discard presses buffered before reap.
            self._playback_ready_at = time.time()
        self.view = CaptureView(self.view.generation)
        try:
            state = future.result()
        except Exception as exc:
            _log(f"record processing failed: {type(exc).__name__}")
            state = "error"
        _write_state(state=state)

    def _process(self, session: _Recording, duration: float, reason: str | None,
                 autosend: bool) -> str:
        from_wake = session.trigger == "wake"
        playback = session.trigger == "playback"
        was_key, was_mode = session.key, session.mode
        reason = reason or ("release" if was_mode == "hold" else was_mode)
        session.trace(f"stop reason={reason}")
        wav = session.directory / "rec.wav"
        outcome = "error"
        delivery = "skipped"
        try:
            stop_recording(session.proc)
            if self._stop_event.is_set():
                outcome = "cancelled"
                return "idle"
            if duration < MIN_RECORDING:
                outcome = "short"
                self._notice("Recording too short")
                return "idle"
            if not wav.is_file() or wav.stat().st_size == 0:
                outcome = "empty"
                self._notice("Error: empty recording file")
                return "error"
            if KEEP_AUDIO_DIR is not None:
                try:
                    KEEP_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
                    shutil.copy(wav, KEEP_AUDIO_DIR / f"rec-{int(time.time())}.wav")
                except OSError as exc:
                    session.trace(f"archive_error={type(exc).__name__}")
                    self._notice("Could not archive recording")
            # Provenance: say WHAT started this recording and HOW LONG it ran,
            # so a late finish (e.g. a forgotten toggle hitting max_hold)
            # never shows up as an unexplained "Processing speech...".
            if from_wake:
                trig = "wake word"
            else:
                trig = was_mode or "key"
                if was_key:
                    trig += f" {_key_label(was_key)}"
            if duration >= MAX_HOLD:
                trig += f", hit max_hold {MAX_HOLD:g}s"
            else:
                trig += f", {duration:.0f}s"
            self._notice(f"Processing speech... ({trig})")
            session.trace("processing")
            try:
                _, preview = _transcribe_copy(wav, language=LIVE_LANGUAGE if playback else None,
                                              cancel=self._stop_event)
                outcome = "ok"
                delivery = "copied"
            except CancelledError:
                outcome = delivery = "cancelled"
                return "idle"
            except RuntimeError as exc:
                outcome = "no_speech" if str(exc) == "Nothing recognized" else "stt_error"
                if isinstance(exc, ClipboardError):
                    outcome, delivery = "ok", "copy_error"
                msg = str(exc)
                if msg != "Nothing recognized":
                    # whisper down / cold / timed out: keep the audio so the
                    # words are not lost (the temp dir is removed below).
                    saved = save_failed(wav)
                    if saved is not None:
                        session.trace("retry_saved")
                        msg += " — recording kept, run `shipboard retry`"
                self._notice(msg)
                return "idle" if outcome == "no_speech" else "error"
            if self._stop_event.is_set():
                delivery = "cancelled"
                return "idle"
            if session.autosend or autosend:
                try:
                    send_keys(enter=BOTH_SEND_ENTER)
                    delivery = "sent"
                except Exception as exc:
                    delivery = "send_error"
                    self._notice(f"Copied, but not sent: {exc}")
                    return "error"
                self._notice("Sent" if from_wake else f"Sent: {preview}")
                return "sent"
            self._notice(f"Copied: {preview}")
            return "copied"
        finally:
            shutil.rmtree(session.directory, ignore_errors=True)
            session.lock.close()
            session.trace(f"complete processing={outcome} delivery={delivery}")

    def _playback_busy(self, event) -> bool:
        bind = self._binding_for(event.code)
        if not bind or not any(bind.get(k) in ("playback", "live", "live_paste")
                               for k in ("tap", "toggle", "hold")):
            return False
        self._reap_live()
        if self._live is not None and self._live.stopping.is_set():
            self._notice("Finishing live transcription. Press again after it stops.")
            return True
        if self._processing or (self._playback_ready_at and event.timestamp() < self._playback_ready_at):
            self._notice("Pressed during Whisper processing. Press again to start.")
            return True
        return False

    def shutdown(self) -> None:
        """Stop an in-flight recording and drop its lock/tmp dir (SIGTERM/exit path).

        Without this the pw-record child outlives the daemon and keeps the
        microphone open. Safe to call when idle and more than once.
        """
        self._closing = True
        self._stop_event.set()
        if self._live is not None:
            self._live.stop(cancel=True)
            self._live.join()
            self._reap_live()
        session = self._take_record()
        if session:
            self._cancel(session)
            _write_state(state="idle")
        for reader in self._readers:
            reader.join()
        self._io.shutdown(wait=True)
        self._reap_processing()
        self._notices.shutdown(wait=True)
        self.view = CaptureView(self.view.generation, "closed")

    @staticmethod
    def _cancel(session: _Recording) -> None:
        session.trace("stop reason=cancel")
        try:
            stop_recording(session.proc)
        except Exception as exc:
            session.trace(f"stop_error={type(exc).__name__}")
        finally:
            shutil.rmtree(session.directory, ignore_errors=True)
            session.lock.close()
            session.trace("complete processing=cancelled delivery=skipped")

    def _paste(self, enter: bool) -> None:
        if self._stop_event.is_set():
            return
        try:
            send_keys(enter=enter)
        except Exception as exc:
            self._notice(f"Failed to send: {exc}")

    def _do_action(self, action: str, key: str, mode: str) -> None:
        if not action or self._closing:
            return
        if action == "playback":
            # Never start the microphone silence watcher for an output monitor.
            self._start_record(key, mode, "Playback → Whisper", playback=True)
            return
        if action in ("live", "live_paste"):
            self._start_live(key, mode, paste=action == "live_paste")
            return
        if action == "paste":
            self._io.submit(self._paste, SEND_ENTER)
            return
        if action in ("record", "record_send"):
            # toggle/tap/hold share same start; autosend differs
            autosend = (action == "record_send")
            if self.view.recording:
                # if same key toggles, finish; else ignore if another recording active
                if self.view.key == key and not self._stop_blocked():
                    self._finish_record(autosend=autosend)
                return
            if self._start_record(key=key, mode=mode, autosend=autosend):
                # tap AND toggle have no "release to stop" (tap: the release
                # already fired the start; toggle: same gesture when toggle
                # overrides tap), so a single press needs its own stop signal:
                # auto-finish after silence instead of hanging till max_hold
                # and surfacing minutes later as an unexplained notification.
                if mode in ("tap", "toggle") and TAP_STOP_SILENCE > 0:
                    self._start_reader("tap-silence", self._tap_silence_watch, self.view.generation)
            return

    def _start_reader(self, name, target, *args):
        self._readers = [reader for reader in self._readers if reader.is_alive()]
        reader = threading.Thread(name=name, target=target, args=args, daemon=True)
        reader.start()
        self._readers.append(reader)

    def _tap_silence_watch(self, gen: int | None = None) -> None:
        """Auto-stop a tap/toggle-started recording once speech goes quiet.

        Shares the wake listener's timer and RMS threshold
        but with its own pw-cat meter, independent of the wake word engine.
        `gen` pins the watcher to ONE recording: a watcher left over from a
        previous cycle must never stop the next one.
        """
        if gen is None:
            gen = self.view.generation

        def active():
            view = self.view
            return (view.generation == gen and view.phase == "recording"
                    and view.trigger == "key" and view.mode in ("tap", "toggle"))

        if not active():
            return
        cmd = ["pw-cat", "--record", "--rate", str(RATE), "--channels",
               str(CHANNELS), "--format", "s16", "--raw", "-"]
        if RECORD_TARGET:
            cmd += ["--target", RECORD_TARGET]
        try:
            proc = _ns.open_stream(cmd)
        except (OSError, RuntimeError) as exc:
            _log(f"tap silence: pw-cat failed ({exc}) — auto-stop off")
            return
        try:
            timer = SilenceTimer(time.monotonic(), TAP_START_GRACE, TAP_STOP_SILENCE,
                                 _WAKE_SILENCE_RMS, speech_ends_grace=True)
            try:
                vad = new_vad()
            except RuntimeError as exc:
                _log(f"tap silence: {exc} — auto-stop off")
                return
            while active():
                raw = _ns.read_frame(proc.stdout, int(RATE * CHANNELS * 2 * 0.08), active)
                if not raw or not active():
                    break
                now = time.monotonic()
                rms = _rms_s16(raw)
                if vad is not None and len(raw) != vad.size * 4:
                    _log("tap silence: incomplete VAD frame — auto-stop off")
                    break
                speech = vad.speech(raw) if vad is not None else None
                stop, meter = timer.feed(now, rms, speech)
                _write_state(meter=meter, gen=gen)
                if stop:
                    self.requests.put(Stop(gen, "silence"))
                    break
        finally:
            _ns.close_stream(proc)

    def _debounced(self, code: int, now: float) -> bool:
        """True if this press follows the key's previous event too closely
        and must be ignored (its matching release is then ignored too)."""
        last = self._last_key_event.get(code)
        if KEY_DEBOUNCE > 0 and last is not None and now - last < KEY_DEBOUNCE:
            self._ignored_down.add(code)
            return True
        self._last_key_event[code] = now
        return False

    def _note_release(self, code: int, now: float) -> bool:
        """Record a release; False if it belongs to an ignored press."""
        if code in self._ignored_down:
            self._ignored_down.discard(code)
            return False
        self._last_key_event[code] = now
        return True

    def _stop_blocked(self) -> bool:
        """A tap/toggle recording that just started can't be key-stopped yet."""
        if not (STOP_GUARD > 0 and self.view.recording
                and self.view.mode in ("tap", "toggle")):
            return False
        if time.monotonic() - self.view.started < STOP_GUARD:
            _log(f"stop ignored: pressed {time.monotonic() - self.view.started:.2f}s "
                 f"after start (stop_guard {STOP_GUARD:g}s)")
            return True
        return False

    def _on_key_press(self, code: int) -> None:
        bind = self._binding_for(code)
        if bind is None:
            return
        key = bind["key"]
        tap = bind.get("tap", "") or ""
        hold = bind.get("hold", "") or ""
        toggle = bind.get("toggle", "") or ""
        # Consume the release too, so stopping cannot start a second recording.
        if ((key or "").lower() == "rightalt"
                and any(action in ("record", "record_send") for action in (toggle or tap, hold))
                and self.view.wake_started is not None):
            generation = self.view.generation
            self._ignored_down.add(code)
            self._key_down.pop(code, None)
            self._finish_record(generation=generation, reason="wake_key")
            return
        thr = float(bind.get("hold_threshold", _HOLD_THRESHOLD_DEFAULT))
        # toggle overrides tap
        if toggle:
            tap = ""
        # toggle path: press toggles recording
        if toggle:
            # if already recording from this key in toggle mode -> stop
            if self.view.recording and self.view.key == key and self.view.mode == "toggle":
                if not self._stop_blocked():
                    self._finish_record()
                return
            # if not recording, decide if this is hold vs toggle based on pending hold
            # need to defer: if hold also present, don't start toggle immediately; wait for threshold
            if hold and not self.view.recording:
                # defer toggle/hold decision: set pending deadline
                self._key_down[code] = time.monotonic()
                self._pending_hold[code] = time.monotonic() + thr
                return
            # no hold, immediate toggle start
            if not self.view.recording:
                self._do_action(toggle, key, "toggle")
            return
        # no toggle: handle hold+tap
        if hold and tap:
            # defer decision until release or threshold
            self._key_down[code] = time.monotonic()
            self._pending_hold[code] = time.monotonic() + thr
            return
        if hold and not tap:
            # only hold: wait for threshold then start; short press ignored (idempotent)
            self._key_down[code] = time.monotonic()
            self._pending_hold[code] = time.monotonic() + thr
            return
        if tap and not hold:
            # only tap: defer to release (release starts or stops recording for record, or pastes for paste)
            # idempotent with hold: hold+tap handled above, this is tap-only
            self._key_down[code] = time.monotonic()
            return
        # fallback: nothing

    def _on_key_release(self, code: int) -> None:
        bind = self._binding_for(code)
        if bind is None:
            return
        key = bind["key"]
        tap = bind.get("tap", "") or ""
        hold = bind.get("hold", "") or ""
        toggle = bind.get("toggle", "") or ""
        if toggle:
            tap = ""
        was_down = self._key_down.pop(code, None)
        pending = self._pending_hold.pop(code, None)
        fired = code in self._hold_fired
        if fired:
            self._hold_fired.discard(code)
            # hold was active, release finishes recording
            if self.view.recording and self.view.key == key and self.view.mode == "hold":
                self._finish_record()
            return
        # hold not yet fired
        if toggle and hold and pending is not None:
            # short release before threshold -> toggle action
            if was_down is not None:
                self._do_action(toggle, key, "toggle")
            return
        if hold and tap and pending is not None:
            # short release -> tap, else would have fired hold
            self._do_action(tap, key, "tap")
            return
        if hold and not tap and pending is not None:
            # only hold, short press ignored (or treat as hold if you want)
            # idempotent: do nothing on short tap when only hold is set
            return
        if tap and not hold:
            # only tap: release fires tap — tap as toggle (first release starts, second release stops)
            if self.view.recording and self.view.key == key and self.view.mode == "tap":
                if not self._stop_blocked():
                    self._finish_record()
                return
            if not self.view.recording:
                self._do_action(tap, key, "tap")
            return

    # (legacy shims removed — see _on_key_press/_on_key_release)

    def run(self) -> None:
        import evdev

        _write_state(state="running", pid=os.getpid())
        if WAKEWORD_ENABLED:
            self._start_reader("wake-listener", _wake_listen, self, self._stop_event)
        devices = _watch_devices()
        if not devices and KEY_BINDINGS:
            hint = _input_access_issue()
            msg = "Daemon: trigger keys not found on evdev (wake words still on)"
            if hint:
                msg += f"\n{hint}"
            self._notice(msg)
            if hint:
                print(f"shipboard: {hint}", file=sys.stderr)
        # build code map
        code_map = {}
        for b in KEY_BINDINGS:
            try:
                code_map[_key_code(b["key"])] = b
            except SystemExit:
                pass
        rescan_at = time.monotonic() + _RESCAN_INTERVAL
        while not self.exit_requested:
            now = time.monotonic()
            self._drain_requests()
            self._reap_live()
            # hold threshold expiry
            for code, deadline in list(self._pending_hold.items()):
                if code not in self._key_down:
                    continue
                if now >= deadline and code not in self._hold_fired:
                    bind = self._binding_for(code)
                    if bind is None:
                        continue
                    hold = bind.get("hold", "") or ""
                    if not hold:
                        continue
                    if not _still_pressed(devices, code):
                        # Leave the pending decision for the queued release.
                        continue
                    # fire hold
                    self._hold_fired.add(code)
                    key = bind["key"]
                    # if not already recording, start hold recording
                    if not self.view.recording:
                        try:
                            self._do_action(hold, key, "hold")
                        except Exception as exc:
                            _log(f"hold action error: {exc!r}")
            generation = self.view.generation
            if self.view.recording and now - self.view.started > MAX_HOLD:
                try:
                    self._finish_record(generation=generation, reason="max_hold")
                except Exception as exc:
                    _log(f"max-hold finish error: {exc!r}")

            if now >= rescan_at:
                # Hot-plugged keyboards, or one that re-enumerated after
                # suspend, appear here; ones that vanished were dropped on
                # their read error below.
                rescan_at = now + _RESCAN_INTERVAL
                fresh = _watch_devices(exclude={d.path for d in devices})
                if fresh:
                    _log("input devices added: "
                         + ", ".join(f"{d.path} ({d.name})" for d in fresh))
                    devices.extend(fresh)
            if not devices:
                time.sleep(0.05)
                continue
            r, _, _ = select.select(devices, [], [], 0.05)
            for dev in r:
                try:
                    for event in dev.read():
                        if event.type != evdev.ecodes.EV_KEY:
                            continue
                        if event.value == 2:  # auto-repeat
                            continue
                        code = event.code
                        if code not in code_map and code not in self._key_down and code not in self._hold_fired:
                            continue
                        try:
                            if event.value == 1:
                                # Duplicate down must not swallow the real release.
                                if code in self._key_down:
                                    continue
                                if self._playback_busy(event) or (
                                    self._processing and code_map.get(code, {}).get("tap") != "paste"
                                ):
                                    self._ignored_down.add(code)
                                    continue
                                if self._debounced(code, event.timestamp()):
                                    continue
                                self._key_down.setdefault(code, now)
                                self._on_key_press(code)
                            elif event.value == 0:
                                if not self._note_release(code, event.timestamp()):
                                    continue
                                self._on_key_release(code)
                        except Exception as exc:  # one bad event must not kill the daemon
                            _log(f"key handler error: {exc!r}")
                except (OSError, ValueError):
                    devices = [d for d in devices if d != dev]
                    try:
                        dev.close()
                    except Exception:
                        pass
