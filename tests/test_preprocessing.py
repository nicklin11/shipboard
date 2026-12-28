"""Synthetic graph, module lifecycle and endpoint tests (no audio devices)."""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import audio, preprocessing as prep
from shipboard.silence import SilenceTimer


def node(name, serial, media):
    return {"type": "PipeWire:Interface:Node",
            "info": {"props": {"node.name": name, "object.serial": serial,
                               "media.class": media}}}


graph = [
    node("mic", 11, "Audio/Source"), node("speakers", 22, "Audio/Sink"),
    node("other", 33, "Audio/Sink"),
    {"props": {"metadata.name": "default"}, "metadata": [
        {"subject": 0, "key": "default.audio.source", "value": {"name": "mic"}},
        {"subject": 0, "key": "default.audio.sink", "value": {"name": "speakers"}},
    ]},
]
assert prep._resolve(graph, "source", "") == "11"
assert prep._resolve(graph, "sink", "other") == "33"
assert prep._resolve(graph, "source", "11") == "11"
for requested in ("speakers", "absent"):
    try:
        prep._resolve(graph, "source", requested)
    except RuntimeError:
        pass
    else:
        raise AssertionError("sink or missing source accepted")

args = json.loads(prep._module_args("11", "22", "test"))
assert args["monitor.mode"] is True
assert args["capture.props"]["target.object"] == "11"
assert args["sink.props"]["target.object"] == "22"
assert args["source.props"]["node.name"] == "test"
assert args["sink.props"]["node.dont-fallback"] is True

with patch.object(prep.config, "AUDIO_AEC", False):
    assert prep.target_args("mic") == ["--target", "mic"]
    assert prep.target_args("") == []

with (patch.object(prep.config, "AUDIO_AEC", True),
      patch.object(prep.config, "RECORD_TARGET", ""),
      patch.object(prep.config, "AEC_PLAYBACK_TARGET", ""),
      patch.object(prep.config, "WAKEWORD_ENABLED", True),
      patch.object(prep, "validate"),
      patch.object(prep, "_graph", return_value=graph),
      patch.object(prep, "_find_source", return_value="44"),
      patch.object(prep.subprocess, "Popen") as spawn):
    proc = spawn.return_value
    proc.poll.return_value = None
    with prep.session(daemon=True):
        assert prep.active_target() == "44"
        assert prep.target_args("mic")[:2] == ["--target", "44"]
        assert "--properties=" in prep.target_args("mic")[2]
        with patch.object(audio.subprocess, "Popen") as record:
            audio.start_recording(Path("fake.wav"))
            assert record.call_args.args[0][:1] == ["pw-record"]
            assert "44" in record.call_args.args[0]
            assert "mic" not in record.call_args.args[0]
        # A lost reference can destroy the source while pw-cli keeps running.
        for serial in (None, "45"):
            with patch.object(prep, "_find_source", return_value=serial):
                try:
                    prep.active_target()
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("stale or replaced AEC source accepted")
        proc.poll.return_value = 1
        try:
            prep.target_args("mic")
        except RuntimeError:
            pass
        else:
            raise AssertionError("raw fallback after filter death")
        proc.poll.return_value = None
    proc.terminate.assert_called_once()
    proc.wait.assert_called_once()
    assert prep._active is None
    with patch.object(prep.config, "WAKEWORD_ENABLED", False):
        try:
            with prep.session(daemon=True):
                raise AssertionError("keyboard-only filter should not open")
        except RuntimeError:
            pass

with (patch.object(prep.config, "AUDIO_AEC", True),
      patch.object(prep.config, "RECORD_TARGET", ""),
      patch.object(prep.config, "AEC_PLAYBACK_TARGET", ""),
      patch.object(prep, "validate"),
      patch.object(prep, "_graph", return_value=graph),
      patch.object(prep, "_find_source", return_value=None),
      patch.object(prep.time, "monotonic", side_effect=[0, 0, 6]),
      patch.object(prep.time, "sleep"),
      patch.object(prep.subprocess, "Popen") as spawn):
    spawn.return_value.poll.return_value = None
    try:
        with prep.session():
            raise AssertionError("missing filter should refuse capture")
    except RuntimeError:
        pass
    spawn.return_value.terminate.assert_called_once()
    assert prep._active is None

engine = MagicMock()
engine.is_speech.side_effect = [False, True, False, False]
vad = prep.SpeechVad(engine, 16000)
assert vad.speech(bytes(2560))
assert engine.is_speech.call_count == 4  # don't short-circuit VAD state
try:
    vad.speech(bytes(1280))
except ValueError:
    pass
else:
    raise AssertionError("partial frame counted as silence")

timer = SilenceTimer(0., 0., .15, .02)
assert not timer.feed(0., .5, False)[0]
assert not timer.feed(.08, .5, True)[0]
assert not timer.feed(.16, .5, False)[0]
assert not timer.feed(.24, .5, False)[0]
stop, meter = timer.feed(.32, .5, False)
assert stop and meter["speech"] is False
timer = SilenceTimer(0., 0., .15, .02)
assert not timer.feed(0., .5)[0]
assert not timer.feed(.16, .5)[0]
assert not timer.feed(.32, .5)[0]

# If installed locally, confirm the native VAD can consume real PCM.
try:
    import webrtcvad
except ImportError:
    pass  # optional extra is not installed in the base CI job
else:
    assert not prep.SpeechVad(webrtcvad.Vad(2), 16000).speech(bytes(2560))
print("preprocessing checks passed")
