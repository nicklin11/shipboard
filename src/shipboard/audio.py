"""Recording (PipeWire pw-record via the platform adapter).

With ``noise_suppression`` enabled, recording instead streams pw-cat through
the APM helper into a WAV written here, so Whisper sees the same denoised
audio as the wake/VAD paths. Disabled: unchanged pw-record behaviour.
"""

from __future__ import annotations

import signal
import subprocess
import threading
import wave
from contextlib import suppress
from pathlib import Path

from . import ns as _ns
from . import platform_adapters as _plat
from .config import CHANNELS, RATE, RECORD_TARGET


class _NsRecorder:
    """pw-cat -> APM helper -> WAV writer thread (Popen-shaped interface)."""

    def __init__(self, path: Path):
        cmd = ["pw-cat", "--record", "--rate", str(RATE), "--channels",
               str(CHANNELS), "--format", "s16", "--raw", "-"]
        if RECORD_TARGET:
            cmd += ["--target", RECORD_TARGET]
        self._chain = _ns.open_stream(cmd)
        try:
            self._wav = wave.open(str(path), "wb")
            self._wav.setnchannels(CHANNELS)
            self._wav.setsampwidth(2)
            self._wav.setframerate(RATE)
            self._thread = threading.Thread(target=self._pump, daemon=True)
            self._thread.start()
        except BaseException:
            with suppress(Exception):
                self._wav.close()
            _ns.close_stream(self._chain)
            raise

    def _pump(self):
        try:
            while True:
                data = self._chain.stdout.read(8192)
                if not data:
                    break
                self._wav.writeframes(data)
        except (OSError, ValueError):
            pass
        finally:
            with suppress(Exception):
                self._wav.close()
            _ns.close_stream(self._chain)

    def poll(self):
        return None if self._thread.is_alive() else 0

    def send_signal(self, sig):
        if sig == signal.SIGINT:
            self._chain.terminate()
        else:
            self._chain._src.send_signal(sig)

    def kill(self):
        self._chain.kill()

    def wait(self, timeout=None):
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise subprocess.TimeoutExpired("noise suppression", timeout)
        return 0


def start_recording(path: Path):
    if _ns.config.NOISE_SUPPRESSION:
        return _NsRecorder(path)
    return _plat.start_recording(
        path, rate=RATE, channels=CHANNELS,
        target=RECORD_TARGET or None,
    )


def stop_recording(proc) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=5)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        proc.wait()
