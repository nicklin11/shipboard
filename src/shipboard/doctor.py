"""Passive installation checks. Only print fixed labels, never probe output."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import sys
import time
from contextlib import closing
from importlib.machinery import PathFinder

from . import backend, config, logstate, wake
from .keys import _key_code


def _dependencies(feature, modules, enabled):
    legacy = []
    missing = []
    paths = []
    if feature == "wake":
        paths = [str(p) for p in (wake._WAKE_VENV / "lib").glob("python*/site-packages")]
    for name in modules:
        if PathFinder.find_spec(name) is not None:
            continue
        if feature == "wake" and PathFinder.find_spec(name, paths) is not None:
            legacy.append(name)
        else:
            missing.append(name)
    detail = f"{feature} dependencies"
    if legacy:
        detail += f" (legacy ~/.local/share/shipboard-venv supplies {', '.join(legacy)})"
    if missing:
        detail += f" missing {', '.join(missing)}"
        if enabled:
            detail += f" — install shipboard[{feature}]"
    elif not legacy:
        detail += " available in active Python"
    if not enabled:
        return "disabled", detail
    return ("missing" if missing else "ok"), detail


def _wake_assets():
    try:
        for name in wake._SHERPA_MODEL_FILES:
            path = wake._SHERPA_MODEL_DIR / name
            if not path.is_file():
                yield "missing", "wake model incomplete — restart online to fetch missing files"
                break
            if not path.stat().st_size or not os.access(path, os.R_OK):
                yield "failed", "wake model empty or unreadable — restore a readable model"
                break
        else:
            yield "ok", "wake model files"
    except OSError:
        yield "unknown", "wake model unreadable — check model directory permissions"

    raw = wake._WAKE_MODELS_DIR / "sherpa-kws-raw.txt"
    try:
        lines = wake._keyword_lines()
        tokens = wake._SHERPA_KEYWORDS_FILE.read_text().splitlines()
        labels = [line.rsplit(" ", 1)[-1] for line in tokens if " " in line]
        if (lines and raw.read_text() == "\n".join(lines) + "\n"
                and labels == [line.rsplit(" ", 1)[-1] for line in lines]):
            yield "ok", "wake keyword cache"
        else:
            yield "failed", "stale or incomplete wake keyword cache — check phrases in shipboard setup and restart"
    except FileNotFoundError:
        yield "missing", "wake keyword cache — restart with wake enabled to build it"
    except (OSError, UnicodeError):
        yield "unknown", "wake keyword cache unreadable — check cache files and permissions"


def _audio_graph(playback):
    try:
        rc, output, _ = backend._run(["pw-dump"], timeout=5)
        if rc:
            yield "unknown", "PipeWire graph unavailable — check pw-dump and the user PipeWire service"
            return
        defaults = {}
        nodes = {"source": set(), "sink": set()}
        for obj in json.loads(output):
            if obj.get("type") == "PipeWire:Interface:Node":
                props = obj["info"]["props"]
                kind = {"Audio/Source": "source", "Audio/Source/Virtual": "source",
                        "Audio/Sink": "sink"}.get(props.get("media.class"))
                if kind:
                    for key in ("node.name", "object.serial"):
                        if key in props:
                            nodes[kind].add(str(props[key]))
            elif obj.get("props", {}).get("metadata.name") == "default":
                for entry in obj.get("metadata", []):
                    if entry.get("subject") == 0 and entry.get("key") in (
                            "default.audio.source", "default.audio.sink"):
                        defaults[entry["key"]] = (entry.get("value") or {}).get("name")
        for kind in (("source", "sink") if playback else ("source",)):
            selected = defaults.get(f"default.audio.{kind}")
            if kind == "source" and config.RECORD_TARGET:
                selected = config.RECORD_TARGET
            if selected in nodes[kind]:
                yield "ok", f"PipeWire {kind}"
            else:
                yield "missing", f"PipeWire {kind} — select an available {kind} with wpctl or shipboard setup"
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        yield "unknown", "PipeWire graph unreadable — inspect pw-dump"


def _relay():
    if not config.KEY_BINDINGS:
        return "disabled", "key relay (no key bindings)"
    try:
        import evdev
        required = {_key_code(b["key"]) for b in config.KEY_BINDINGS}
        readable = set()
        relay = set()
        for path in evdev.list_devices():
            try:
                with closing(evdev.InputDevice(path)) as device:
                    codes = device.capabilities().get(evdev.ecodes.EV_KEY, [])
                    readable.update(codes)
                    if device.name == "shipboard-keys":
                        relay.update(codes)
            except OSError:
                continue
        if required <= relay:
            return "ok", "key relay readable"
        if required <= readable:
            return "ok", "trigger keys readable via direct input access"
        return "missing", "trigger keys unavailable — install or update contrib/key-relay with your bound keys"
    except (SystemExit, KeyError, AttributeError):
        return "failed", "invalid key binding — check key names in shipboard setup"
    except (ImportError, OSError):
        return "unknown", "key relay access — check evdev installation and device permissions"


def _daemon():
    # open_lock creates files. Only inspect the lock if it already exists.
    try:
        with open(config.DAEMON_LOCK_PATH, "rb", opener=lambda path, flags:
                  os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                running = False
            except BlockingIOError:
                running = True
    except FileNotFoundError:
        running = False
    except OSError:
        yield "unknown", "daemon lock — check daemon lock permissions"
        return
    if not running:
        yield "failed", "daemon stopped — start shipboard"
        return
    yield "ok", "daemon running"
    state = logstate._current_state(True)
    if not state:
        yield "unknown", "daemon snapshot unavailable — check shipboard status -v"
    elif config.WAKEWORD_ENABLED:
        listener = state.get("listener")
        read = state.get("read")
        if listener in ("failed", "stopped", "disabled"):
            yield "failed", "wake listener inactive — check shipboard status -v and restart"
        elif (listener == "listening" and isinstance(read, (int, float))
              and 0 <= time.monotonic() - read <= 3):
            yield "ok", "wake listener receiving audio"
        else:
            yield "unknown", "wake audio reads stale or starting — recheck shipboard status -v"


def _backend():
    try:
        snapshot = backend._status_snapshot()
    except (OSError, ValueError):
        return "unknown", "backend unavailable — inspect shipboard backend status"
    if snapshot["ready"]:
        return "ok", "backend sleeping on demand" if snapshot["container"]["sleeping"] else "backend ready"
    if not snapshot["url"]["reachable"]:
        return "failed", "backend listener unreachable — check the configured endpoint and proxy"
    return "failed", "backend not ready — inspect shipboard backend status"


def _checks():
    env = "virtual environment" if sys.prefix != sys.base_prefix else "system environment"
    yield "ok", f"Python {sys.version.split()[0]} ({env})"
    if PathFinder.find_spec("evdev") is None:
        yield "missing", "evdev — reinstall shipboard in the active environment"
    actions = {b.get(key) for b in config.KEY_BINDINGS
               for key in ("tap", "toggle", "hold", "double_tap")}
    live = bool(actions & {"live", "live_paste"})
    shared = ("numpy", "sherpa_onnx")
    yield _dependencies("live", ("numpy",) if config.LIVE_ENGINE == "tinyasr" else shared, live)
    yield _dependencies("wake", (*shared, "sentencepiece", "pypinyin"), config.WAKEWORD_ENABLED)
    if config.NOISE_SUPPRESSION:
        from . import ns as _ns
        if _ns.helper_binary().is_file():
            yield "ok", "APM noise-suppression helper (built)"
        elif shutil.which("g++"):
            yield "ok", "APM NS helper builds on first use (needs g++)"
        else:
            yield "missing", "APM NS helper missing — install g++ and webrtc-audio-processing-2"
    if config.ENDPOINT_VAD:
        yield _dependencies("vad", ("webrtcvad",), True)
        if config.CHANNELS != 1 or config.RATE not in (8000, 16000, 32000, 48000):
            yield "missing", "VAD requires mono at 8, 16, 32 or 48 kHz"
    if config.WAKEWORD_ENABLED:
        yield from _wake_assets()
    playback = live or "playback" in actions
    meter = config.TAP_STOP_SILENCE > 0 and any(
        action in ("record", "record_send", "realtime_send")
        for b in config.KEY_BINDINGS
        for action in (b.get("toggle"),
                       None if b.get("toggle") else b.get("tap"),
                       b.get("double_tap")))
    forced = str(config._CFG.get("record_backend", "auto")).strip().lower()
    ffmpeg = forced == "ffmpeg" or (forced in ("", "auto") and not shutil.which("pw-record"))
    if ffmpeg:
        if shutil.which("ffmpeg"):
            yield "ok", "ffmpeg recorder"
        else:
            yield "missing", "ffmpeg recorder — install ffmpeg or configure pw-record"
    tools = []
    if playback or not ffmpeg:
        tools.append("pw-record")
    if config.WAKEWORD_ENABLED or meter:
        tools.append("pw-cat")
    if tools:
        tools.append("pw-dump")
    for tool in tools:
        if shutil.which(tool):
            yield "ok", tool
        else:
            yield "missing", f"{tool} — install PipeWire command-line tools"
    if tools and shutil.which("pw-dump"):
        yield from _audio_graph(playback)
    yield _relay()
    yield from _daemon()
    yield _backend()


def doctor_main() -> int:
    statuses = set()
    for status, detail in _checks():
        print(f"{status:8} {detail}")
        statuses.add(status)
    if statuses & {"failed", "missing"}:
        return 1
    return 2 if "unknown" in statuses else 0
