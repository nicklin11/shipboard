"""Opt-in microphone timing. Only fixed stage names and integer counters."""
import os
import threading
import time

from .logstate import _log


class Trace:
    def __init__(self, session, *, clock=time.monotonic_ns, sink=_log):
        self.session = session
        self.clock = clock
        self.sink = sink
        self.start = clock()
        self.lock = threading.Lock()
        self.remaining = 24000

    def mark(self, stage, frame=0):
        with self.lock:
            if self.remaining:
                self.remaining -= 1
            elif stage not in ("release", "complete"):
                return
            elapsed = (self.clock() - self.start) // 1000
            self.sink(f"latency session={self.session} start_us={self.start // 1000} "
                      f"us={elapsed} frame={frame} stage={stage}")


def enabled(session):
    if os.getenv("SHIPBOARD_TRACE_LATENCY") == "1":
        return Trace(session)
