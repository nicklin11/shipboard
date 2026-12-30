"""Keep import-time scripts isolated while collecting native pytest modules."""
from pathlib import Path

_HERE = Path(__file__).parent
_NATIVE = {"test_config_roundtrip.py", "test_suite.py", "test_hotkey_warning.py", "test_async_stt_queue.py", "test_recording_owner.py"}
collect_ignore = [
    p.name for p in _HERE.glob("test_*.py") if p.name not in _NATIVE
]
