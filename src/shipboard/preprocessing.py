"""Opt-in PipeWire/WebRTC preprocessing for microphone capture.

The local pw-cli process owns the module; no persistent PipeWire configuration
or default-device changes are required. Playback-only transcription is separate.
"""
from contextlib import contextmanager
import json
import shutil
import subprocess
import sys
import time
from uuid import uuid4

from . import config

_active = None
STRICT_PROPERTIES = (
    "{ node.dont-fallback=true node.dont-reconnect=true node.dont-move=true }"
)


def _graph():
    try:
        return json.loads(subprocess.check_output(["pw-dump"], timeout=3))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError("AEC: cannot inspect PipeWire graph (check pw-dump)") from exc


def _nodes(graph, kinds):
    return [obj.get("info", {}).get("props", {}) for obj in graph
            if obj.get("type") == "PipeWire:Interface:Node"
            and obj.get("info", {}).get("props", {}).get("media.class") in kinds]


def _default(graph, kind):
    for obj in graph:
        if obj.get("props", {}).get("metadata.name") == "default":
            for entry in obj.get("metadata", []):
                if entry.get("subject") == 0 and entry.get("key") == f"default.audio.{kind}":
                    value = entry.get("value")
                    if isinstance(value, dict):
                        return value.get("name")
    return None


def _resolve(graph, kind, requested):
    kinds = ("Audio/Source", "Audio/Source/Virtual") if kind == "source" else ("Audio/Sink",)
    wanted = requested or _default(graph, kind)
    for props in _nodes(graph, kinds):
        name = props.get("node.name")
        serial = props.get("object.serial")
        if wanted and wanted in (name, str(serial)) and serial is not None:
            if kind == "source" and (str(name).startswith("shipboard-aec-")
                                      or str(name).endswith(".monitor")):
                break
            return str(serial)
    raise RuntimeError(f"AEC: select an available microphone or output ({kind})")


def _module_args(source, sink, name):
    # JSON is a valid subset of PipeWire's SPA-JSON property syntax. Pin both
    # streams to the selected serials to avoid silently switching to raw audio.
    def stream(serial):
        return {"target.object": serial, "node.dont-fallback": True,
                "node.dont-reconnect": True, "node.dont-move": True}
    return json.dumps({
        "library.name": "aec/libspa-aec-webrtc",
        "monitor.mode": True,
        "audio.rate": 48000,
        "capture.props": {**stream(source), "node.name": name + "-capture"},
        "sink.props": {**stream(sink), "node.name": name + "-reference"},
        "source.props": {"node.name": name, "node.description": "Shipboard AEC",
                         "priority.session": 0, "node.virtual": True},
    })


def _stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _find_source(name, graph):
    for props in _nodes(graph, ("Audio/Source", "Audio/Source/Virtual")):
        if props.get("node.name") == name and props.get("object.serial") is not None:
            return str(props["object.serial"])
    return None


def validate():
    if config.AUDIO_AEC:
        if sys.platform != "linux" or any(not shutil.which(tool) for tool in
                                          ("pw-cli", "pw-dump", "pw-record", "pw-cat", "setpriv")):
            raise RuntimeError("AEC: install PipeWire tools, WebRTC AEC module and util-linux")
        forced = str(config._CFG.get("record_backend", "auto")).strip().lower()
        if forced not in ("", "auto", "pw-record"):
            raise RuntimeError("AEC: record_backend must be auto or pw-record")
    if config.ENDPOINT_VAD:
        new_vad()


@contextmanager
def session(*, daemon=False):
    """Own the temporary filter for a daemon or one-shot recording."""
    global _active
    validate()
    if not config.AUDIO_AEC:
        yield
        return
    if daemon and not config.WAKEWORD_ENABLED:
        raise RuntimeError("AEC experiment requires wakeword_enabled in daemon mode; "
                           "use --seconds for one-shot or disable audio_aec")
    graph = _graph()
    source = _resolve(graph, "source", config.RECORD_TARGET)
    sink = _resolve(graph, "sink", config.AEC_PLAYBACK_TARGET)
    name = "shipboard-aec-" + uuid4().hex
    # pw-cli -m keeps the client-local module alive. setpriv makes it exit
    # when its parent dies, including a daemon SIGKILL.
    try:
        proc = subprocess.Popen(
            ["setpriv", "--pdeathsig", "TERM", "pw-cli", "-m", "load-module",
             "libpipewire-module-echo-cancel", _module_args(source, sink, name)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise RuntimeError("AEC: cannot start PipeWire filter") from exc
    try:
        deadline = time.monotonic() + 5
        while proc.poll() is None and time.monotonic() < deadline:
            serial = _find_source(name, _graph())
            if serial:
                _active = (proc, serial, name)
                break
            time.sleep(.1)
        if _active is None:
            raise RuntimeError("AEC: filter source did not appear; check PipeWire WebRTC AEC module")
        yield
    finally:
        _active = None
        _stop(proc)


def active_target():
    if not config.AUDIO_AEC:
        return None
    # pw-cli can outlive its module after a pinned device disappears.
    # Check once per new capture, never in the per-frame audio loop.
    active = _active
    if (active is None or active[0].poll() is not None
            or _find_source(active[2], _graph()) != active[1]):
        raise RuntimeError("AEC: processed source unavailable; restart Shipboard")
    return active[1]


def target_args(raw_target):
    target = active_target()
    if target is not None:
        return ["--target", target, "--properties=" + STRICT_PROPERTIES]
    return ["--target", raw_target] if raw_target else []


class SpeechVad:
    """WebRTC VAD accepts 20 ms mono PCM; classify an 80 ms read as speech
    if at least one subframe contains speech (conservative endpointing)."""
    def __init__(self, engine, rate):
        self.engine = engine
        self.rate = rate
        self.size = rate * 2 // 50

    def speech(self, raw):
        if len(raw) != self.size * 4:
            raise ValueError("incomplete VAD frame")
        # Always feed every frame to preserve WebRTC VAD's internal history.
        decisions = [self.engine.is_speech(raw[i:i + self.size], self.rate)
                     for i in range(0, len(raw), self.size)]
        return any(decisions)


def new_vad():
    if not config.ENDPOINT_VAD:
        return None
    if config.CHANNELS != 1 or config.RATE not in (8000, 16000, 32000, 48000):
        raise RuntimeError("VAD requires mono PCM at 8, 16, 32 or 48 kHz")
    try:
        import webrtcvad
    except ImportError as exc:
        raise RuntimeError("VAD: install shipboard[vad]") from exc
    return SpeechVad(webrtcvad.Vad(2), config.RATE)
