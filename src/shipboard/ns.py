"""Optional WebRTC-APM noise suppression for every capture path.

When ``noise_suppression`` is enabled, raw ``pw-cat`` samples pass through the
small native APM helper (the same library Chromium uses for getUserMedia NS)
before keyword spotting, silence metering and WAV recording. The helper is
built once from the shipped C++ source into the state dir; no browser,
EasyEffects or PipeWire routing changes are involved. Disabled (the default)
capture is byte-for-byte the previous behaviour.
"""
import os
import shutil
import subprocess
from pathlib import Path

from . import config

_CACHE = Path.home() / ".local/share/shipboard/apm_filter"
_INCLUDE = "/usr/include/webrtc-audio-processing-2"


def helper_binary():
    override = os.getenv("SHIPBOARD_APM_BIN")
    if override:
        return Path(override)
    return _CACHE


def ensure_helper():
    """Return the helper path, building it once if needed (strict: no fallback)."""
    target = helper_binary()
    if target.is_file() and os.access(target, os.X_OK):
        return target
    src = Path(__file__).with_name("apm_filter.cpp")
    cxx = shutil.which("g++") or shutil.which("c++")
    if not src.is_file() or cxx is None or not Path(_INCLUDE).is_dir():
        raise RuntimeError(
            "NS: cannot build APM helper (need g++ and webrtc-audio-processing-2 headers)")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".build")
    cmd = [cxx, "-O2", "-std=c++17", str(src), "-o", str(tmp),
           "-lwebrtc-audio-processing-2", "-I" + _INCLUDE]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("NS: APM helper build failed") from exc
    tmp.replace(target)
    return target


def validate():
    if config.NOISE_SUPPRESSION:
        ensure_helper()
        if config.NS_LEVEL not in ("low", "moderate", "high", "veryhigh"):
            raise RuntimeError("NS: noise_suppression_level must be low|moderate|high|veryhigh")


class _Chain:
    """pw-cat -> apm_filter with the Popen surface existing callers use."""

    def __init__(self, src, filt):
        self._src, self._filt = src, filt
        self.stdout = filt.stdout

    def poll(self):
        return self._src.poll()

    def send_signal(self, sig):
        """Stop the source while the filter drains buffered PCM."""
        self._src.send_signal(sig)

    def terminate(self):
        for proc in (self._src, self._filt):
            try:
                proc.terminate()
            except Exception:
                pass

    def wait(self, timeout=None):
        try:
            return self._src.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.terminate()
            return self._src.wait()


def open_stream(cmd):
    """Start a capture command; insert the APM helper when NS is enabled."""
    if not config.NOISE_SUPPRESSION:
        return subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
    helper = ensure_helper()
    src = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        filt = subprocess.Popen(
            [str(helper), str(config.RATE), config.NS_LEVEL],
            stdin=src.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as exc:
        src.terminate()
        raise RuntimeError("NS: cannot start APM helper") from exc
    src.stdout.close()
    return _Chain(src, filt)
