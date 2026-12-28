#!/usr/bin/env python3
"""WebRTC VAD endpointing: frame classification and SilenceTimer speech mode.

Runs in a subprocess from test_suite.py with a throwaway HOME.
"""
import sys
from pathlib import Path
from unittest.mock import MagicMock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from shipboard import vad as vad_mod  # noqa: E402
from shipboard.silence import SilenceTimer  # noqa: E402

engine = MagicMock()
engine.is_speech.side_effect = [False, True, False, False]
vad = vad_mod.SpeechVad(engine, 16000)
assert vad.speech(bytes(2560))
assert engine.is_speech.call_count == 4  # don't short-circuit VAD state
try:
    vad.speech(bytes(1280))
except ValueError:
    pass
else:
    raise AssertionError("partial frame counted as silence")

# Speech flag, not RMS, drives quiet: loud-but-no-speech still counts quiet.
timer = SilenceTimer(0., 0., .15, .02)
assert not timer.feed(0., .5, False)[0]
assert not timer.feed(.08, .5, True)[0]
assert not timer.feed(.16, .5, False)[0]
assert not timer.feed(.24, .5, False)[0]
stop, meter = timer.feed(.32, .5, False)
assert stop and meter["speech"] is False

# Without speech=, RMS behaviour is unchanged.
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
    assert not vad_mod.SpeechVad(webrtcvad.Vad(2), 16000).speech(bytes(2560))

print("vad checks passed")
