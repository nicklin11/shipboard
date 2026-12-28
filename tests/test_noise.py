#!/usr/bin/env python3
"""APM noise-suppression plumbing: disabled passthrough and helper chaining.

Runs in a subprocess from test_suite.py with a throwaway HOME. The chaining
test uses a fake helper (``cat``) via SHIPBOARD_APM_BIN, so no compiler or
WebRTC library is needed; the native build is exercised manually/doctor-side.
"""
import os
import sys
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

# Enabled with a fake helper: pw-cat is chained into the helper.
import tempfile

fake = Path(tempfile.mkdtemp()) / "fake_apm.sh"
fake.write_text("#!/bin/sh\ncat\n")
fake.chmod(0o755)
env = patch.dict(os.environ, SHIPBOARD_APM_BIN=str(fake))
with env, patch.object(ns.config, "NOISE_SUPPRESSION", True), \
        patch.object(ns.config, "NS_LEVEL", "low"), \
        patch.object(ns.config, "RATE", 16000):
    chain = ns.open_stream(["pw-cat", "-r", "-"])
    assert chain.stdout is not None
    chain.terminate()
    # Level validation is strict: a typo must not silently pick a level.
    with patch.object(ns.config, "NS_LEVEL", "loud"):
        try:
            ns.validate()
        except RuntimeError:
            pass
        else:
            raise AssertionError("bad NS level accepted")

from shipboard.silence import wake_noise_gate

assert wake_noise_gate([.02] * 39, .06) == 0
assert wake_noise_gate([.02] * 50 + [.9] * 15, .06) == .025
assert wake_noise_gate([.2] * 65, .06) == .06

print("noise checks passed")
