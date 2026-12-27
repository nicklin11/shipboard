"""Deterministic 80 ms frame sequences, no audio packages needed."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard.silence import SilenceTimer

for tap in (True, False):
    timer = SilenceTimer(0., .8, .15, .1, speech_ends_grace=tap)
    assert not timer.feed(0., .1)[0]
    assert not timer.feed(.08, 0.)[0]
    assert not timer.feed(.16, 0.)[0]
    assert timer.feed(.24, 0.)[0] == tap
    assert not timer.feed(.8, 0.)[0]  # lost frames reset progress
    assert not timer.feed(.88, 0.)[0]
    assert not timer.feed(.96, .1)[0]  # exact threshold resets quiet
    assert not timer.feed(1.04, 0.)[0]
    assert not timer.feed(1.12, 0.)[0]
    assert timer.feed(1.2, 0.)[0]
    for i in range(3750):
        assert not timer.feed(1.28 + i * .08, .11)[0]
