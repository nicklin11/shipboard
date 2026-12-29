"""State file, log line helper, daemon-liveness lock, `status` output."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .locks import open_lock
from .config import (DAEMON_LOCK_PATH, DEFAULT_CONFIG_PATH, KEY_BINDINGS,
                     MAX_HOLD, MIN_RECORDING, NORMALIZE, PASTE_COMBO,
                     RECORD_TARGET, SEND_ENTER, WAKEWORD_ENABLED,
                     WAKEWORD_KEYWORDS, WHISPER_URL, TINYASR_DIR, TINYASR_LANG,
                     _DOUBLE_TAP_WINDOW_DEFAULT, _HOLD_THRESHOLD_DEFAULT)
from .keys import _key_label

STATE_PATH = Path(
    os.environ.get(
        "SHIPBOARD_STATE", "~/.local/state/shipboard/state.json"
    )
).expanduser()


def _log(msg: str) -> None:
    try:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)
    except Exception:
        pass


_snapshot = {}
_state_lock = threading.Lock()
_last_sample = {}


def _write_state(**fields: object) -> None:
    """Merge independent listener and cycle updates in the daemon process."""
    with _state_lock:
        if fields.get("state") == "running":
            _snapshot.clear()
            _last_sample.clear()
            _snapshot.update(log_path=getattr(sys.stdout, "shipboard_log_path", None),
                             listener="starting" if WAKEWORD_ENABLED else "disabled",
                             source=RECORD_TARGET or "default", maximum=MAX_HOLD,
                             capture="idle", processing_active=0, queue_depth=0, queued_jobs=0)
        if "state" in fields:
            for key in ("trigger", "started", "meter", "generation"):
                _snapshot.pop(key, None)
            _last_sample.pop("meter", None)
            _snapshot["ts"] = int(time.time())
        if "listener" in fields:
            _snapshot.pop("reason", None)
        if "meter" in fields and fields.pop("gen") != _snapshot.get("generation"):
            fields.pop("meter")
            if not fields:
                return
        if "read" in fields or "meter" in fields:
            channel = "read" if "read" in fields else "meter"
            now = time.monotonic()
            if now - _last_sample.get(channel, -1) < .5:
                return
            _last_sample[channel] = now
        fields.pop("text", None)  # Even opt-in previews stay out of runtime state.
        _snapshot.update(fields)
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=STATE_PATH.parent,
                                             delete=False) as tmp:
                tmp.write(json.dumps(_snapshot))
            try:
                os.replace(tmp.name, STATE_PATH)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        except OSError:
            pass


def _current_state(running):
    try:
        data = json.loads(STATE_PATH.read_text())
        if running and isinstance(data, dict) and data.get("pid") == int(
                Path(DAEMON_LOCK_PATH).read_text()):
            return data
    except (ValueError, OSError):
        pass
    return {}


def _progress(st, now):
    def fmt(value, suffix="s", digits=2):
        return f"{value:.{digits}f}{suffix}" if isinstance(value, (int, float)) else "unknown"

    def age(key):
        value = st.get(key)
        if isinstance(value, (int, float)) and value <= now:
            return now - value

    print(f"last read: {fmt(age('read'))} ago")
    print(f"recording: {st.get('trigger', 'unknown')} | elapsed {fmt(age('started'))}"
          f" | maximum {fmt(st.get('maximum'))}")
    meter = st.get("meter") or {}
    if not isinstance(meter, dict) or now - meter.get("sample", -10) > 2:
        meter = {}
    print(f"silence:   grace left {fmt(meter.get('grace'))}"
          f" | quiet {fmt(meter.get('quiet'))} / {fmt(meter.get('target'))}")
    print(f"level:     RMS {fmt(meter.get('rms'), '', 5)}"
          f" | threshold {fmt(meter.get('threshold'), '', 5)}")
    if "speech" in meter:
        print(f"           VAD: {'speech' if meter['speech'] else 'non-speech'} (RMS for reference only)")
    elif meter and meter["rms"] >= meter["threshold"]:
        print("           At or above threshold, quiet timer reset.")


def _daemon_running() -> bool:
    try:
        fh = open_lock(DAEMON_LOCK_PATH)
    except OSError:
        return False
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        fh.close()


def _status_main(verbose=False) -> int:
    running = _daemon_running()
    st = _current_state(running)
    now = time.monotonic()
    print(f"daemon:    {'running' if running else 'stopped'}")
    if running:
        print(f"file log:  {st.get('log_path', 'unknown') or 'disabled'}")
    print(f"config:    {DEFAULT_CONFIG_PATH}")
    mic = f"TinyASR ({TINYASR_LANG}, CPU)" if TINYASR_DIR else WHISPER_URL
    print(f"stt:       {mic}")
    if KEY_BINDINGS:
        hdr = "keys:"
        for b in KEY_BINDINGS:
            k = _key_label(b["key"])
            thr = b.get("hold_threshold", _HOLD_THRESHOLD_DEFAULT)
            parts = []
            if b.get("toggle"): parts.append(f"toggle={b['toggle']}")
            if b.get("double_tap"):
                win = b.get("double_tap_window", _DOUBLE_TAP_WINDOW_DEFAULT)
                parts.append(f"double_tap={b['double_tap']}@{float(win):g}s")
            if b.get("hold"): parts.append(f"hold={b['hold']}@{thr:g}s")
            if b.get("tap"): parts.append(f"tap={b['tap']}")
            print(f"{hdr:<11} {k:<14} {' | '.join(parts) if parts else '(off)'}")
            hdr = "           "
    else:
        print("keys:      (none — wake words only)")
    print(f"paste:     {PASTE_COMBO} | Enter: {'yes' if SEND_ENTER else 'no'}"
          f" | max_hold {MAX_HOLD}s | min_rec {MIN_RECORDING}s")
    print(f"normalize: {'on' if NORMALIZE else 'off'}")
    listener = st.get("listener", "unknown" if running else "stopped")
    reason = st.get("reason", "")
    if listener == "listening" and not 0 <= now - st.get("read", -10) <= 3:
        listener, reason = "unknown", "audio reads stale"
    print(f"wakeword:  configured {'on' if WAKEWORD_ENABLED else 'off'} | {listener}"
          + (f" ({reason})" if reason else ""))
    if WAKEWORD_ENABLED:
        print(f"           {WAKEWORD_KEYWORDS}")
    src = st.get("source", RECORD_TARGET)
    if not src or src == "default":
        try:
            out = subprocess.run(["pactl", "get-default-source"],
                                 capture_output=True, text=True, timeout=3)
            src = f"default ({out.stdout.strip() or 'unknown'})"
        except Exception:
            src = "default (system)"
    print(f"source:    {src}")
    if st:
        cap = st.get('capture')
        if cap:
            print(f"capture:   {cap}")
        processing = "active" if st.get("processing_active") else "idle"
        print(f"processing: {processing} | queue depth {st.get('queue_depth', 0)}"
              f" (queued {st.get('queued_jobs', 0)})")
        print(f"last:      {st.get('state', 'unknown')} @ "
              + time.strftime("%H:%M:%S", time.localtime(st.get("ts", 0))))
    if verbose:
        _progress(st, now)
    return 0
