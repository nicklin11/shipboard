"""Run doctor against a fake session. No audio, HTTP, input events or writes."""
import fcntl
import io
import json
import sys
import tempfile
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import evdev

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import backend, config, doctor, logstate, wake  # noqa: E402
from shipboard.live import model  # noqa: E402

tmp = tempfile.TemporaryDirectory()
root = Path(tmp.name)
config.DAEMON_LOCK_PATH = root / "daemon.lock"
logstate.DAEMON_LOCK_PATH = config.DAEMON_LOCK_PATH
logstate.STATE_PATH = root / "snapshot"
config.KEY_BINDINGS = []
config.WAKEWORD_ENABLED = False
config.RECORD_TARGET = "private-input"
wake.WAKEWORD_KEYWORDS = "private phrase:record"
wake._WAKE_MODELS_DIR = root
wake._SHERPA_MODEL_DIR = root / "model"
wake._SHERPA_KEYWORDS_FILE = root / "keywords"
wake._WAKE_VENV = root / "legacy"
backend.GUARD_CHECK = root / "guard"
backend.HEALTH_URL = "http://private-token@localhost"
backend._docker = lambda: "docker"
backend._listening = lambda url: True
installed = {"evdev"}
legacy = set()
doctor.PathFinder = SimpleNamespace(find_spec=lambda name, paths=None:
                                  True if name in (installed if paths is None else legacy) else None)
doctor.shutil = SimpleNamespace(which=lambda tool: tool)
forbidden = Mock(side_effect=AssertionError("active probe"))
wake.urllib_request.urlretrieve = wake.urllib_request.urlopen = forbidden
model.model_dir = model.urlopen = forbidden
wake.subprocess.Popen = forbidden

graph = [
    {"type": "PipeWire:Interface:Node",
     "info": {"props": {"media.class": "Audio/Source", "node.name": "private-input"}}},
    {"type": "PipeWire:Interface:Node",
     "info": {"props": {"media.class": "Audio/Sink", "node.name": "private-output"}}},
    {"props": {"metadata.name": "default"},
     "metadata": [{"subject": 0, "key": "default.audio.sink", "value": {"name": "private-output"}}]},
]


def probe(cmd, timeout):
    if cmd == ["pw-dump"]:
        return 0, json.dumps(graph), ""
    if cmd[:2] == ["docker", "info"]:
        return 0, "version", ""
    if cmd[:2] == ["docker", "inspect"]:
        return 0, "exited|none|0", ""
    if cmd[:3] == ["systemctl", "--user", "is-active"]:
        return 0, "active", ""
    raise AssertionError(cmd)


backend._run = probe


def files():
    return {p: p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


def check(code, *expected):
    before = files()
    output = io.StringIO()
    with redirect_stdout(output), redirect_stderr(output):
        result = doctor.doctor_main()
    text = output.getvalue()
    assert result == code, text
    assert "private" not in text.lower(), text
    assert files() == before
    forbidden.assert_not_called()
    for part in expected:
        assert part in text, text


check(1, "daemon stopped")
lock = config.DAEMON_LOCK_PATH.open("w")
lock.write("123")
lock.flush()
fcntl.flock(lock, fcntl.LOCK_EX)
check(2, "snapshot unavailable")
logstate.STATE_PATH.write_text(json.dumps({"pid": 123, "reason": "private-error"}))
check(0, "disabled live", "disabled wake", "backend sleeping on demand")
config._CFG["record_backend"] = "ffmpeg"
doctor.shutil.which = lambda tool: tool if tool == "ffmpeg" else None
check(0, "ffmpeg recorder")
config._CFG["record_backend"] = "pw-record"
check(1, "missing  pw-record", "missing  pw-dump")
doctor.shutil.which = lambda tool: tool
config.WAKEWORD_ENABLED = True
check(1, "shipboard[wake]", "wake model incomplete", "missing  wake keyword cache")
wake._SHERPA_MODEL_DIR.mkdir()
for name in wake._SHERPA_MODEL_FILES:
    (wake._SHERPA_MODEL_DIR / name).write_bytes(b"fixture")
installed.update({"numpy", "sherpa_onnx", "sentencepiece", "pypinyin"})
raw = root / "sherpa-kws-raw.txt"
raw.write_text("private stale phrase")
wake._SHERPA_KEYWORDS_FILE.write_text("A B @PRIVATE_PHRASE\n")
check(1, "stale or incomplete")
raw.write_text("PRIVATE PHRASE @PRIVATE_PHRASE\n")
logstate.STATE_PATH.write_text(json.dumps({"pid": 123, "listener": "listening", "read": 0}))
check(2, "audio reads stale")
logstate.STATE_PATH.write_text(json.dumps({"pid": 123, "listener": "listening", "read": time.monotonic()}))
check(0, "wake listener receiving audio", "disabled live")
installed.remove("numpy")
legacy.add("numpy")
(wake._WAKE_VENV / "lib/python3/site-packages").mkdir(parents=True)
check(0, "legacy ~/.local/share/shipboard-venv supplies numpy")
config.KEY_BINDINGS = [{"key": "pause", "toggle": "live"}]
evdev.list_devices = lambda: []
check(1, "shipboard[live]", "trigger keys unavailable")
evdev.list_devices = lambda: ["private-device"]
evdev.InputDevice = lambda path: SimpleNamespace(
    name="shipboard-keys", close=lambda: None,
    capabilities=lambda: {evdev.ecodes.EV_KEY: [evdev.ecodes.KEY_PAUSE]})
installed.add("numpy")
check(0, "key relay readable", "ok       live", "ok       wake", "PipeWire sink")
config.KEY_BINDINGS = [{"key": "private-invalid", "toggle": "record"}]
check(1, "invalid key binding")
doctor.shutil.which = lambda tool: None if tool == "pw-cat" else tool
config.RECORD_TARGET = "private-missing"
backend._listening = lambda url: False
check(1, "missing  pw-cat", "missing  PipeWire source", "backend listener unreachable")
graph.clear()
backend._run = lambda cmd, timeout: (1, "", "private-error")
check(1, "unknown  PipeWire graph unavailable", "backend listener unreachable")
lock.close()
tmp.cleanup()
