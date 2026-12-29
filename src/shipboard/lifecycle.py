"""Immutable messages crossing the daemon loop boundary."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class CaptureView:
    generation: int = 0
    phase: Literal["idle", "recording", "live", "finalizing", "closed"] = "idle"
    trigger: str | None = None
    started: float = 0.
    key: str | None = None
    mode: str | None = None

    @property
    def busy(self) -> bool:
        return self.phase != "idle"

    @property
    def recording(self) -> bool:
        return self.phase in ("recording", "live")

    @property
    def wake_started(self) -> float | None:
        return self.started if self.recording and self.trigger == "wake" else None


@dataclass(frozen=True)
class WakeStart:
    generation: int
    autosend: bool
    realtime: bool = False


@dataclass(frozen=True)
class Stop:
    generation: int
    reason: str


@dataclass(frozen=True)
class Paste:
    generation: int
    enter: bool
