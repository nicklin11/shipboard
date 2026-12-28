"""WebRTC VAD speech endpointing for the 80 ms silence meter.

Off by default (``endpoint_vad``). When enabled, ``SilenceTimer`` classifies
frames by speech presence instead of RMS level; the recorded PCM is untouched.
"""
from . import config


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
