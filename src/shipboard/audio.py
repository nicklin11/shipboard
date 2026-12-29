"""Recording (PipeWire pw-record via the platform adapter).

With ``noise_suppression`` enabled, recording instead streams pw-cat through
the APM helper into a WAV written here, so Whisper sees the same denoised
audio as the wake/VAD paths. Disabled: unchanged pw-record behaviour.
"""

from __future__ import annotations

import queue
import signal
import subprocess
import threading
import wave
from contextlib import suppress
from pathlib import Path

from . import ns as _ns
from . import platform_adapters as _plat
from .config import CHANNELS, RATE, RECORD_TARGET


class _PcmRecorder:
    """pw-cat -> APM helper -> WAV writer thread (Popen-shaped interface)."""

    def __init__(self, path: Path, recognition=None):
        self.recognition = recognition
        self.meter = queue.Queue(maxsize=4)
        self.error = None
        self.stopping = False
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
                data = self._chain.stdout.read(2560 if self.recognition else 8192)
                if not data:
                    if self.recognition and not self.stopping:
                        self.error = RuntimeError("Microphone disconnected")
                    break
                self._wav.writeframes(data)
                if self.recognition:
                    self.recognition.feed(data)
                    try:
                        self.meter.put_nowait(data)
                    except queue.Full:
                        pass
        except (OSError, ValueError) as exc:
            self.error = exc
        finally:
            try:
                self._wav.close()
            except Exception as exc:
                self.error = exc
            _ns.close_stream(self._chain)

    def poll(self):
        return None if self._thread.is_alive() else 0

    def send_signal(self, sig):
        if self.recognition:
            # Let the filter drain its pipe before closing the WAV.
            self.stopping = True
            self._chain.send_signal(sig)
        elif sig == signal.SIGINT:
            self._chain.terminate()
        else:
            self._chain._src.send_signal(sig)

    def kill(self):
        self._chain.kill()

    def wait(self, timeout=None):
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise subprocess.TimeoutExpired("PCM capture", timeout)
        return 0


def start_recording(path: Path, recognition=None):
    if recognition:
        if (RATE, CHANNELS) != (16000, 1):
            raise RuntimeError("TinyASR requires mono 16 kHz")
        return _PcmRecorder(path, recognition)
    if _ns.config.NOISE_SUPPRESSION:
        return _PcmRecorder(path)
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
