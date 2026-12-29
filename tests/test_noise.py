#!/usr/bin/env python3
"""APM noise-suppression plumbing: disabled passthrough and helper chaining.

Runs in a subprocess from test_suite.py with a throwaway HOME. The chaining
test uses a fake helper (``cat``) via SHIPBOARD_APM_BIN, so no compiler or
WebRTC library is needed; the native build is exercised manually/doctor-side.
"""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from shipboard import audio, ns  # noqa: E402

# Disabled: open_stream is a plain Popen and recording stays on pw-record.
with patch.object(ns.config, "NOISE_SUPPRESSION", False):
    with patch.object(ns.subprocess, "Popen") as popen:
        popen.return_value.stdout = "raw"
        proc = ns.open_stream(["pw-cat", "-r"])
        assert popen.call_args.args[0] == ["pw-cat", "-r"]
        assert proc.stdout == "raw"
    with patch.object(audio._plat, "start_recording") as rec:
        audio.start_recording(Path("x.wav"))
        rec.assert_called_once()

# Real pipes and child cleanup, with no microphone or PipeWire dependency.
with tempfile.TemporaryDirectory() as directory, patch.multiple(
        ns.config, NOISE_SUPPRESSION=True, NS_LEVEL="low", RATE=16000):
    fake = Path(directory) / "fake_apm.sh"
    fake.write_text('#!/bin/sh\n[ "$1 $2" = "16000 low" ] || exit 1\nexec cat\n')
    fake.chmod(0o755)
    pcm = bytes(range(32))
    with patch.dict(os.environ, SHIPBOARD_APM_BIN=str(fake)):
        chain = ns.open_stream([sys.executable, "-c", f"import os; os.write(1, {pcm!r})"])
        try:
            assert chain.wait(timeout=3) == 0
            assert chain.stdout.read() == pcm
        finally:
            chain.terminate()
            chain.stdout.close()
            chain._filt.wait(timeout=3)
    # Level validation is strict: a typo must not silently pick a level.
    with patch.object(ns.config, "NS_LEVEL", "loud"):
        try:
            ns.validate()
        except RuntimeError:
            pass
        else:
            raise AssertionError("bad NS level accepted")

print("noise checks passed")
