"""Silence timing for successive 80 ms audio frames."""
from dataclasses import dataclass


@dataclass
class SilenceTimer:
    start: float
    grace: float
    target: float
    threshold: float
    speech_ends_grace: bool = False
    last: float | None = None
    quiet_since: float | None = None
    spoke: bool = False

    def feed(self, now: float, rms: float, speech: bool | None = None) -> tuple[bool, dict]:
        # Allow scheduling jitter, but never credit a stalled input as quiet.
        if self.last is not None and now - self.last > 0.24:
            self.quiet_since = None
        self.last = now
        loud = rms >= self.threshold if speech is None else speech
        self.spoke |= loud
        remaining = max(0., self.start + self.grace - now)
        if self.speech_ends_grace and self.spoke:
            remaining = 0.
        if loud or remaining:
            self.quiet_since = None
        elif self.quiet_since is None:
            self.quiet_since = now
        quiet = now - self.quiet_since if self.quiet_since is not None else 0.
        return self.quiet_since is not None and quiet >= self.target, dict(
            sample=now, rms=rms, threshold=self.threshold, grace=remaining,
            quiet=quiet, target=self.target,
            **({"speech": speech} if speech is not None else {}))


def wake_noise_gate(levels, ceiling):
    """Estimate background from idle 80 ms reads, excluding the last 1.2 s."""
    background = sorted(list(levels)[:-15])
    if len(background) < 25:
        return 0.0  # Insufficient history, use VAD alone.
    return min(ceiling, 1.25 * background[int(len(background) * .9)])
