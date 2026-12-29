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
from dataclasses import dataclass
from pathlib import Path
from typing import IO
from uuid import uuid4

from .actions import _notify, send_keys
from .audio import start_recording, stop_recording
from .failed import save_failed
from .locks import open_lock
from .live.hotkey import LiveSession
from .live.playback import record_wav
from .config import (BOTH_SEND_ENTER, CHANNELS, KEEP_AUDIO_DIR,
                     KEY_BINDINGS, KEY_DEBOUNCE, LIVE_LANGUAGE, LOCK_PATH, STOP_GUARD, MAX_HOLD, MIN_RECORDING,
                     RATE, RECORD_TARGET, SEND_ENTER, TAP_START_GRACE,
                     TAP_STOP_SILENCE, WAKEWORD_ENABLED,
                     _DOUBLE_TAP_WINDOW_DEFAULT, _HOLD_THRESHOLD_DEFAULT)
from .keys import _key_code, _key_label
from .logstate import _log, _write_state
from .stt import ClipboardError, _transcribe_copy, copy_transcript
from .realtime import Output
from .tinyasr import Engine, Recognition
from .config import SHOW_TRANSCRIPT, TINYASR_DIR, TINYASR_LANG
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
            if keys and wanted & set(keys) and getattr(dev, "name", "") != "shipboard-output":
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
            if any(b.get(k) in ("record", "record_send")
                   for k in ("tap", "toggle", "double_tap")):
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
    recognition: Recognition | None = None
    output: Output | None = None

    def trace(self, event: str) -> None:
        elapsed = time.monotonic() - self.started
        _log(f"session={self.id} trigger={self.trigger} mode={self.mode} "
             f"elapsed={elapsed:.3f} {event}")


@dataclass(frozen=True)
class _PendingTap:
    deadline: float
    binding: dict
    generation: int
    recording: bool


class _Daemon:
    def __init__(self) -> None:
        self.recording = False
        self._session: _Recording | None = None
        self._closing = False
        self._engine = Engine(Path(TINYASR_DIR).expanduser(), TINYASR_LANG) if TINYASR_DIR else None
        self._stop_event = threading.Event()
        self._live: LiveSession | None = None
        self._playback_ready_at = 0.0
        self.rec_t0 = 0.0
        self.grace_deadline: float | None = None
        self.pause_down = False
        self.wake_rec = False
        self._inject_q: queue.Queue[tuple[bool, _Recording | None]] = queue.Queue()
        # _finish_record is reachable from the key path, the silence watcher
        # and the max-hold check — the claim lock makes sure only one of
        # them stops/transcribes a cycle (otherwise: double notifications).
        self._rec_claim = threading.Lock()
        self._rec_gen = 0  # bumped per started recording; pins a watcher
        # key->behaviour state
        self._key_down: dict[int, float] = {}  # code -> down_time
        self._hold_fired: set[int] = set()  # codes where hold threshold already fired
        self._pending_hold: dict[int, float] = {}  # code -> deadline
        self._pending_tap: dict[int, _PendingTap] = {}  # code -> deferred single-tap deadline
        self._double_tap_consumed: set[int] = set()  # second press already fired double_tap
        self._last_key_event: dict[int, float] = {}  # code -> last accepted press/release
        self._ignored_down: set[int] = set()  # presses swallowed by debounce
        self._rec_key: str | None = None  # which key started current recording
        self._rec_mode: str | None = None  # "hold" | "toggle" | "tap"
        # quick map code -> binding
        self._code_to_bind: dict[int, dict] = {}
        for b in KEY_BINDINGS:
            try:
                c = _key_code(b["key"])
                self._code_to_bind[c] = b
            except SystemExit:
                pass

    def _binding_for(self, code: int) -> dict | None:
        return self._code_to_bind.get(code)

    def _start_record(self, key: str | None = None, mode: str | None = None,
                      notify_label: str | None = None, *, playback: bool = False,
                      wake: bool = False, autosend: bool = False, realtime: bool = False) -> bool:
        if self.recording or self._closing:
            return False
        # Acquire lock + tmp dir + recorder as one unit: on ANY failure
        # (foreign-owned lock file, forced-but-missing backend, no pw-record)
        # release what was taken and report, instead of leaking the flock/tmp
        # dir and propagating out of run() into a systemd crash loop.
        lock_fh = None
        tmp_dir: Path | None = None
        recognition = None
        try:
            if realtime and not self._engine:
                raise RuntimeError("realtime_send requires tinyasr_dir")
            output = Output() if realtime else None
            lock_fh = open_lock(LOCK_PATH)
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                lock_fh.close()
                lock_fh = None
                return False
            tmp_dir = Path(tempfile.mkdtemp(prefix="shipboard-"))
            wav = tmp_dir / "rec.wav"
            if not playback and getattr(self, "_engine", None):
                def preview(text):
                    if output:
                        with self._rec_claim:
                            if not self._closing and self._session and self._session.recognition is recognition:
                                output.submit(text)
                    if SHOW_TRANSCRIPT and sys.__stderr__ and sys.__stderr__.isatty():
                        with self._rec_claim:
                            if self._session and self._session.recognition is recognition:
                                print("\r\033[K" + text[-72:], end="", file=sys.__stderr__, flush=True)

                recognition = Recognition(self._engine, preview)
                recognition.start()
                proc = start_recording(wav, recognition)
            else:
                proc = record_wav(wav) if playback else start_recording(wav)
        except Exception as exc:
            if recognition:
                recognition.cancel()
            _log(f"record start failed: {type(exc).__name__}")
            if lock_fh is not None:
                try:
                    lock_fh.close()
                except OSError:
                    pass
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            _notify("shipboard", f"Cannot start recording: {exc}")
            return False

        trigger = "wake" if wake else "playback" if playback else "key"
        action = "realtime_send" if realtime else "record_send" if autosend else "record"
        session = _Recording(trigger, mode or action,
                             key, autosend, time.monotonic(), proc, tmp_dir, lock_fh, uuid4().hex, recognition, output)
        with self._rec_claim:
            if not self._closing:
                self._session = session
                self._rec_gen += 1
                self.rec_t0 = session.started
                self._rec_key, self._rec_mode = key, mode
                self.wake_rec = wake
                self.recording = True
                generation = self._rec_gen
            else:
                generation = None
        if generation is None:
            self._cancel(session)
            return False
        session.trace("start")
        _write_state(state="recording", trigger=mode if trigger == "key" else trigger,
                     started=session.started, generation=generation)
        label = notify_label or (_key_label(key) if key else "wake word")
        _notify("shipboard", f"Recording... ({session.mode} {label})")
        return True

    def _start_live(self, key: str, mode: str, paste: bool) -> None:
        if self.recording:
            return
        try:
            session = LiveSession(paste)
            session.start()
        except BlockingIOError:
            _notify("shipboard", "Another recording is in progress")
            return
        except Exception as exc:
            _notify("shipboard", f"Cannot start playback transcription: {exc}")
            return
        self._live = session
        self.recording = True
        self.wake_rec = False
        self._rec_gen += 1
        self.rec_t0 = time.monotonic()
        self._rec_key, self._rec_mode = key, mode

    def _reap_live(self) -> None:
        # Keep the cycle occupied until the final words have been delivered.
        if self._live is not None and not self._live.is_alive():
            self._live = None
            self._rec_key = self._rec_mode = None
            self.recording = False

    def _claim_record(self, generation=None) -> _Recording | None:
        """Transfer all resources together. Only the winner may stop or clean up."""
        with self._rec_claim:
            if generation is not None and generation != self._rec_gen:
                return None
            session = self._session
            if session is not None:
                if session.recognition and SHOW_TRANSCRIPT and sys.__stderr__ and sys.__stderr__.isatty():
                    print("\r\033[K", end="", file=sys.__stderr__, flush=True)
                self._session = None
                self.recording = self.wake_rec = False
                self._rec_key = self._rec_mode = None
            return session

    def _finish_record(self, *, generation=None, reason=None, autosend=False) -> None:
        if self._live is not None:
            if generation is None or generation == self._rec_gen:
                self._live.stop()
            return
        session = self._claim_record(generation)
        if session is None:
            return
        duration = time.monotonic() - session.started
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
            if session.output:
                session.output.close()
            if duration < MIN_RECORDING:
                outcome = "short"
                _write_state(state="idle")
                _notify("shipboard", "Recording too short")
                return
            if not wav.is_file() or wav.stat().st_size == 0:
                outcome = "empty"
                _write_state(state="error")
                _notify("shipboard", "Error: empty recording file")
                return
            if KEEP_AUDIO_DIR is not None:
                KEEP_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
                shutil.copy(wav, KEEP_AUDIO_DIR / f"rec-{int(time.time())}.wav")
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
            _notify("shipboard", f"Processing speech... ({trig})")
            _write_state(state="processing")
            session.trace("processing")
            try:
                if session.recognition:
                    if session.proc.error or session.proc.poll() is None:
                        raise RuntimeError("Incomplete PCM capture")
                    text = session.recognition.finish()
                    with self._rec_claim:
                        if self._closing:
                            return
                        if session.output:
                            sent = session.output.finish(text, BOTH_SEND_ENTER)
                            outcome = "ok"
                            delivery = "sent" if sent else "copied"
                            _write_state(state=delivery)
                            _notify("shipboard", "Real-time dictation complete" if sent else
                                    "Check the draft. Full transcript copied without submitting.")
                            return
                        _, preview = copy_transcript(text)
                elif playback:
                    _, preview = _transcribe_copy(wav, language=LIVE_LANGUAGE)
                else:
                    _, preview = _transcribe_copy(wav)
                outcome = "ok"
                delivery = "copied"
            except RuntimeError as exc:
                outcome = "no_speech" if str(exc) == "Nothing recognized" else "stt_error"
                if isinstance(exc, ClipboardError):
                    outcome, delivery = "ok", "copy_error"
                msg = str(exc)
                if msg != "Nothing recognized":
                    # On recognition failure keep the audio so the
                    # words are not lost (the temp dir is removed below).
                    saved = save_failed(wav)
                    if saved is not None:
                        session.trace("retry_saved")
                        msg += " — recording kept, run `shipboard retry`"
                _write_state(
                    state="idle" if str(exc) == "Nothing recognized" else "error",
                )
                _notify("shipboard", msg)
                return
            if self._closing:
                delivery = "cancelled"
                return
            if session.autosend or autosend:
                if from_wake:
                    with self._rec_claim:
                        if self._closing:
                            delivery = "cancelled"
                        else:
                            self._inject_q.put((BOTH_SEND_ENTER, session))
                            delivery = "queued"
                    return
                try:
                    send_keys(enter=BOTH_SEND_ENTER)
                    delivery = "sent"
                except Exception as exc:
                    delivery = "send_error"
                    _write_state(state="error")
                    _notify("shipboard", f"Copied, but not sent: {exc}")
                    return
                _write_state(state="sent")
                _notify("shipboard", f"Sent: {preview}")
            else:
                _write_state(state="copied")
                _notify("shipboard", f"Copied: {preview}")
        finally:
            if session.output:
                session.output.close()
            if session.recognition:
                session.recognition.cancel()
            shutil.rmtree(session.directory, ignore_errors=True)
            if delivery != "queued":
                session.trace(f"complete processing={outcome} delivery={delivery}")
                session.lock.close()
            if playback:
                # evdev timestamps use CLOCK_REALTIME by default. A press queued
                # during synchronous inference must not start a later recording.
                self._playback_ready_at = time.time()

    def _playback_busy(self, event) -> bool:
        bind = self._binding_for(event.code)
        if not bind or not any(bind.get(k) in ("playback", "live", "live_paste")
                               for k in ("tap", "toggle", "hold", "double_tap")):
            return False
        self._reap_live()
        if self._live is not None and self._live.stopping.is_set():
            _notify("shipboard", "Finishing live transcription. Press again after it stops.")
            return True
        if self._playback_ready_at and event.timestamp() < self._playback_ready_at:
            _notify("shipboard", "Pressed during Whisper processing. Press again to start.")
            return True
        return False

    def shutdown(self) -> None:
        """Stop an in-flight recording and drop its lock/tmp dir (SIGTERM/exit path).

        Without this the pw-record child outlives the daemon and keeps the
        microphone open. Safe to call when idle and more than once.
        """
        self._stop_event.set()
        getattr(self, "_pending_tap", {}).clear()
        getattr(self, "_double_tap_consumed", set()).clear()
        if getattr(self, "_live", None) is not None:
            self._live.stop(cancel=True)
            self._live.join(timeout=2)
            self._live = None
        with self._rec_claim:
            self._closing = True
        session = self._claim_record()
        if session:
            self._cancel(session)
        self._drain_injections(cancel=True)
        if getattr(self, "_engine", None):
            self._engine.close()

    @staticmethod
    def _cancel(session: _Recording) -> None:
        session.trace("stop reason=cancel")
        try:
            stop_recording(session.proc)
        except Exception as exc:
            session.trace(f"stop_error={type(exc).__name__}")
        finally:
            if session.output:
                session.output.close()
            if session.recognition:
                session.recognition.cancel()
            shutil.rmtree(session.directory, ignore_errors=True)
            session.lock.close()
            session.trace("complete processing=cancelled delivery=skipped")

    def _drain_injections(self, *, cancel=False) -> None:
        while True:
            try:
                enter, session = self._inject_q.get_nowait()
            except queue.Empty:
                return
            delivery = "cancelled"
            try:
                if not cancel:
                    send_keys(enter=enter)
                    delivery = "sent"
                    if session:
                        _write_state(state="sent")
                        _notify("shipboard", "Sent")
            except Exception as exc:
                delivery = "send_error"
                _write_state(state="error")
                _notify("shipboard", f"Failed to send: {exc}")
            finally:
                if session:
                    session.trace(f"complete processing=ok delivery={delivery}")
                    session.lock.close()

    def _do_action(self, action: str, key: str, mode: str) -> None:
        if not action:
            return
        if action == "playback":
            # Never start the microphone silence watcher for an output monitor.
            self._start_record(key, mode, "Playback → Whisper", playback=True)
            return
        if action in ("live", "live_paste"):
            self._start_live(key, mode, paste=action == "live_paste")
            return
        if action == "paste":
            try:
                send_keys(enter=SEND_ENTER)
                _log(f"paste action key={key} mode={mode}")
            except Exception as exc:
                _notify("shipboard", f"Failed to send: {exc}")
            return
        if action in ("record", "record_send", "realtime_send"):
            # toggle/tap/hold share same start; autosend differs
            autosend = (action == "record_send")
            if self.recording:
                # if same key toggles, finish; else ignore if another recording active
                if self._rec_key == key and not self._stop_blocked():
                    self._finish_record(autosend=autosend)
                return
            options = {"realtime": True} if action == "realtime_send" else {}
            if self._start_record(key=key, mode=mode, autosend=autosend, **options):
                # tap AND toggle have no "release to stop" (tap: the release
                # already fired the start; toggle: same gesture when toggle
                # overrides tap), so a single press needs its own stop signal:
                # auto-finish after silence instead of hanging till max_hold
                # and surfacing minutes later as an unexplained notification.
                if mode in ("tap", "toggle") and TAP_STOP_SILENCE > 0:
                    threading.Thread(target=self._tap_silence_watch,
                                     args=(self._rec_gen,),
                                     name="tap-silence", daemon=True).start()
            return

    def _tap_silence_watch(self, gen: int | None = None) -> None:
        """Auto-stop a tap/toggle-started recording once speech goes quiet.

        Shares the wake listener's timer and RMS threshold
        and uses the streaming recorder’s PCM when available.
        `gen` pins the watcher to ONE recording: a watcher left over from a
        previous cycle must never stop the next one.
        """
        if gen is None:
            gen = self._rec_gen
        cmd = ["pw-cat", "--record", "--rate", str(RATE), "--channels",
               str(CHANNELS), "--format", "s16", "--raw", "-"]
        if RECORD_TARGET:
            cmd += ["--target", RECORD_TARGET]
        try:
            session = getattr(self, "_session", None)
            meter_queue = session.proc.meter if session and session.recognition else None
            proc = None if meter_queue else _ns.open_stream(cmd)
        except (OSError, RuntimeError) as exc:
            _log(f"tap silence: pw-cat failed ({exc}) — auto-stop off")
            return
        timer = SilenceTimer(time.monotonic(), TAP_START_GRACE, TAP_STOP_SILENCE,
                             _WAKE_SILENCE_RMS, speech_ends_grace=True)
        try:
            try:
                vad = new_vad()
            except RuntimeError as exc:
                _log(f"tap silence: {exc} — auto-stop off")
                return
            while (self.recording and gen == self._rec_gen
                   and self._rec_mode in ("tap", "toggle")):
                if meter_queue:
                    try:
                        raw = meter_queue.get(timeout=.2)
                    except queue.Empty:
                        continue
                else:
                    raw = proc.stdout.read(int(RATE * CHANNELS * 2 * 0.08))
                if not raw:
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
                    if (self.recording and gen == self._rec_gen
                            and self._rec_mode in ("tap", "toggle")):
                        _log(f"silence stop: {TAP_STOP_SILENCE:.1f}s quiet — finishing")
                        self._finish_record(generation=gen, reason="silence")
                    break
        finally:
            try:
                if proc is not None:
                    proc.terminate()
            except Exception:
                pass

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
        if not (STOP_GUARD > 0 and self.recording
                and self._rec_mode in ("tap", "toggle")):
            return False
        if time.monotonic() - self.rec_t0 < STOP_GUARD:
            _log(f"stop ignored: pressed {time.monotonic() - self.rec_t0:.2f}s "
                 f"after start (stop_guard {STOP_GUARD:g}s)")
            return True
        return False

    def _clear_pending_tap(self, code: int) -> None:
        pending = getattr(self, "_pending_tap", None)
        if pending is not None:
            pending.pop(code, None)

    def _arm_pending_tap(self, code: int, now: float, bind: dict) -> None:
        """Defer the first tap until the double-tap window expires."""
        window = float(bind.get("double_tap_window",
                                _DOUBLE_TAP_WINDOW_DEFAULT))
        self._pending_tap[code] = _PendingTap(
            now + window, bind.copy(), self._rec_gen, self.recording)

    def _expire_pending_taps(self, now: float) -> None:
        for code, pending in list(getattr(self, "_pending_tap", {}).items()):
            # A delayed gesture cannot target a replacement binding or session.
            if (pending.binding != self._binding_for(code)
                    or pending.generation != self._rec_gen
                    or pending.recording != self.recording or self._closing):
                self._clear_pending_tap(code)
                continue
            if now < pending.deadline:
                continue
            self._clear_pending_tap(code)
            bind = pending.binding
            tap = bind.get("tap")
            if not tap:
                continue
            try:
                if tap == "paste" or not self.recording:
                    self._do_action(tap, bind["key"], "tap")
                elif (self._rec_key == bind["key"] and self._rec_mode == "tap"
                      and not self._stop_blocked()):
                    self._finish_record(generation=pending.generation)
            except Exception as exc:
                _log(f"deferred tap action error: {exc!r}")

    def _expire_pending_holds(self, now: float, devices) -> None:
        consumed = getattr(self, "_double_tap_consumed", ())
        for code, deadline in list(self._pending_hold.items()):
            if code not in self._key_down:
                continue
            if code in consumed:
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
                if not self.recording:
                    try:
                        self._do_action(hold, key, "hold")
                    except Exception as exc:
                        _log(f"hold action error: {exc!r}")

    def _gesture_timeout(self, now: float, default: float) -> float:
        pending = getattr(self, "_pending_tap", None)
        deadlines = [t.deadline for t in (pending or {}).values()]
        deadlines.extend(t for t in self._pending_hold.values() if t > now)
        return max(0.0, min(default, min(deadlines) - now)) if deadlines else default

    def _on_key_press(self, code: int, now: float | None = None) -> None:
        bind = self._binding_for(code)
        if bind is None:
            return
        if now is None:
            now = time.monotonic()
        # A press at or after the deadline is the start of a new gesture:
        # deliver the deferred single tap first.
        self._expire_pending_taps(now)
        key = bind["key"]
        tap = bind.get("tap", "") or ""
        hold = bind.get("hold", "") or ""
        toggle = bind.get("toggle", "") or ""
        double_tap = bind.get("double_tap", "") or ""
        # Consume the release too, so stopping cannot start a second recording.
        if ((key or "").lower() == "rightalt"
                and any(action in ("record", "record_send", "realtime_send")
                        for action in (toggle or tap, hold, double_tap))
                and getattr(self, "wake_rec", False)):
            generation = self._rec_gen
            self._ignored_down.add(code)
            self._key_down.pop(code, None)
            self._pending_hold.pop(code, None)
            self._clear_pending_tap(code)
            getattr(self, "_double_tap_consumed", set()).discard(code)
            self._finish_record(generation=generation, reason="wake_key")
            return
        thr = float(bind.get("hold_threshold", _HOLD_THRESHOLD_DEFAULT))
        # toggle overrides tap
        if toggle:
            tap = ""
        # toggle path: press toggles recording
        if toggle:
            # if already recording from this key in toggle mode -> stop
            if self.recording and self._rec_key == key and self._rec_mode == "toggle":
                if not self._stop_blocked():
                    self._finish_record()
                return
            # if not recording, decide if this is hold vs toggle based on pending hold
            # need to defer: if hold also present, don't start toggle immediately; wait for threshold
            if hold and not self.recording:
                # defer toggle/hold decision: set pending deadline
                self._key_down[code] = time.monotonic()
                self._pending_hold[code] = time.monotonic() + thr
                return
            # no hold, immediate toggle start
            if not self.recording:
                self._do_action(toggle, key, "toggle")
            return
        # second short press inside the window -> double tap, on press.
        # It owns this press/release: neither tap nor hold may also run.
        pending_taps = getattr(self, "_pending_tap", None)
        if double_tap and pending_taps and code in pending_taps:
            gesture = pending_taps.pop(code)
            consumed = getattr(self, "_double_tap_consumed", None)
            if consumed is None:
                consumed = self._double_tap_consumed = set()
            consumed.add(code)
            self._pending_hold.pop(code, None)
            # Same toggle lifecycle as a press on a `toggle` binding.
            if self.recording and self._rec_key == key and self._rec_mode == "toggle":
                if not self._stop_blocked():
                    self._finish_record(generation=gesture.generation)
            elif not self.recording:
                self._do_action(double_tap, key, "toggle")
            return
        if hold or tap or double_tap:
            self._key_down[code] = now
            if hold:
                self._pending_hold[code] = now + thr

    def _on_key_release(self, code: int, now: float | None = None) -> None:
        bind = self._binding_for(code)
        if bind is None:
            return
        key = bind["key"]
        tap = bind.get("tap", "") or ""
        hold = bind.get("hold", "") or ""
        toggle = bind.get("toggle", "") or ""
        double_tap = bind.get("double_tap", "") or ""
        consumed = getattr(self, "_double_tap_consumed", None)
        if consumed and code in consumed:
            consumed.discard(code)
            self._key_down.pop(code, None)
            self._pending_hold.pop(code, None)
            self._hold_fired.discard(code)
            return
        if toggle:
            tap = ""
        was_down = self._key_down.pop(code, None)
        pending = self._pending_hold.pop(code, None)
        fired = code in self._hold_fired
        if fired:
            self._hold_fired.discard(code)
            # hold was active, release finishes recording
            if self.recording and self._rec_key == key and self._rec_mode == "hold":
                self._finish_record()
            return
        # hold not yet fired
        if toggle and hold and pending is not None:
            # short release before threshold -> toggle action
            if was_down is not None:
                self._do_action(toggle, key, "toggle")
            return
        if was_down is None:
            return
        if double_tap:
            if now is None:
                now = time.monotonic()
            # A release can beat the next hold poll. Never paste or arm a
            # double tap for a long press, or start recording after release.
            if now < was_down + bind.get("hold_threshold", _HOLD_THRESHOLD_DEFAULT):
                self._arm_pending_tap(code, now, bind)
            return
        if hold:
            if tap and pending is not None:
                self._do_action(tap, key, "tap")
            return
        if tap:
            if self.recording and self._rec_key == key and self._rec_mode == "tap":
                if not self._stop_blocked():
                    self._finish_record()
                return
            if not self.recording:
                self._do_action(tap, key, "tap")
            return

    # (legacy shims removed — see _on_key_press/_on_key_release)

    def run(self) -> None:
        import evdev

        _write_state(state="running", pid=os.getpid())
        if WAKEWORD_ENABLED:
            threading.Thread(
                target=_wake_listen, args=(self, self._stop_event), daemon=True
            ).start()
        devices = _watch_devices()
        if not devices and KEY_BINDINGS:
            hint = _input_access_issue()
            msg = "Daemon: trigger keys not found on evdev (wake words still on)"
            if hint:
                msg += f"\n{hint}"
            _notify("shipboard", msg)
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
        while True:
            now = time.monotonic()
            self._drain_injections()
            self._reap_live()
            # hold threshold expiry and deferred single-tap deadlines
            self._expire_pending_holds(now, devices)
            self._expire_pending_taps(now)
            generation = self._rec_gen
            if self.recording and now - self.rec_t0 > MAX_HOLD:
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
                time.sleep(self._gesture_timeout(time.monotonic(), 0.5))
                continue
            timeout = self._gesture_timeout(time.monotonic(), 0.05)
            r, _, _ = select.select(devices, [], [], timeout)
            for dev in r:
                try:
                    # evdev defaults to realtime. Map queued events onto the
                    # deadline clock so one batch cannot collapse two taps.
                    offset = time.monotonic() - time.time()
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
                                if self._playback_busy(event):
                                    self._ignored_down.add(code)
                                    continue
                                if self._debounced(code, event.timestamp()):
                                    continue
                                self._key_down.setdefault(code, now)
                                if code_map.get(code, {}).get("double_tap"):
                                    self._on_key_press(code, event.timestamp() + offset)
                                else:
                                    self._on_key_press(code)
                            elif event.value == 0:
                                if not self._note_release(code, event.timestamp()):
                                    continue
                                if code_map.get(code, {}).get("double_tap"):
                                    self._on_key_release(code, event.timestamp() + offset)
                                else:
                                    self._on_key_release(code)
                        except Exception as exc:  # one bad event must not kill the daemon
                            _log(f"key handler error: {exc!r}")
                except (OSError, ValueError):
                    devices = [d for d in devices if d != dev]
                    try:
                        dev.close()
                    except Exception:
                        pass
