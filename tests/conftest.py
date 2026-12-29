"""Keep import-time scripts isolated while collecting native pytest modules."""
from pathlib import Path

_HERE = Path(__file__).parent
collect_ignore = [
    p.name for p in _HERE.glob("test_*.py") if p.name not in {"test_suite.py", "test_async_stt_queue.py"}
]
