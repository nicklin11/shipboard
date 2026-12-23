"""A delayed event loop must process a quick release before starting a hold."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import evdev

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import daemon


class EndLoop(Exception):
    pass


class HoldTiming(unittest.TestCase):
    def simulate(self, still_down):
        code = evdev.ecodes.KEY_RIGHTSHIFT
        dev = Mock()
        dev.active_keys.return_value = [code] if still_down else []
        dev.read.side_effect = [[SimpleNamespace(code=code, type=1, value=v, timestamp=lambda: clock[0])] for v in (1, 0)]
        binding = dict(key="rightshift", hold="live_paste", toggle="playback", hold_threshold=.25)
        clock = [0.]
        def poll(devices, writes, errors, timeout):
            if dev.read.call_count == 2:
                raise EndLoop
            return [dev], [], []

        with (patch.object(daemon, "KEY_BINDINGS", [binding]),
              patch.object(daemon, "WAKEWORD_ENABLED", False),
              patch.object(daemon, "_write_state"),
              patch.object(daemon, "_watch_devices", return_value=[dev]),
              patch.object(daemon.time, "monotonic", lambda: clock[0]),
              patch.object(daemon.select, "select", poll)):
            d = daemon._Daemon()
            d._do_action = Mock()
            press = d._on_key_press
            def delayed_press(key):
                press(key)
                clock[0] += .35  # scheduler stalls before next read
            d._on_key_press = delayed_press
            with self.assertRaises(EndLoop):
                d.run()
            return d._do_action

    def test_release_waiting_in_queue(self):
        self.simulate(False).assert_called_once_with("playback", "rightshift", "toggle")

    def test_continuous_hold(self):
        self.simulate(True).assert_called_once_with("live_paste", "rightshift", "hold")


if __name__ == "__main__":
    unittest.main()
