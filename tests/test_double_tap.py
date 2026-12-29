#!/usr/bin/env python3
"""Deterministic double-tap key binding checks.

Covers single tap deferral, double-tap toggle start/stop, hold, window and
hold boundaries, rapid repeated gestures, tap-then-hold, stale deferred taps,
and backward compatibility when double_tap is not configured.
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import config, daemon  # noqa: E402

CODE = daemon._key_code("rightalt")


class Clock:
    def __init__(self, now=1.0):
        self.now = now

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeDevice:
    def __init__(self, pressed):
        self.pressed = pressed

    def active_keys(self):
        return [CODE] if self.pressed else []


def parse_bind(**overrides):
    entry = {
        "key": "rightalt",
        "tap": "paste",
        "hold": "record",
        "double_tap": "record",
        "double_tap_window": 0.2,
        "hold_threshold": 0.25,
    }
    entry.update(overrides)
    return config._parse_key_bindings({"key_bind": [entry]})[0]


def make_daemon(bind):
    d = daemon._Daemon()
    d._code_to_bind = {CODE: bind}
    return d


class DoubleTapTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.time_patch = patch.object(daemon.time, "monotonic",
                                       self.clock.monotonic)
        self.time_patch.start()
        self.addCleanup(self.time_patch.stop)

    def press(self, d, code=CODE):
        d._on_key_press(code)

    def release(self, d, code=CODE):
        d._on_key_release(code)

    def tap(self, d, down, hold=0.03, code=CODE):
        self.clock.now = down
        self.press(d, code)
        self.clock.now = down + hold
        self.release(d, code)

    def test_disabled_double_tap_keeps_immediate_single_tap(self):
        bind = config._parse_key_bindings({"key_bind": [{
            "key": "rightalt", "tap": "paste", "hold": "record",
        }]})[0]
        self.assertEqual(bind["double_tap"], "")
        self.assertEqual(bind["double_tap_window"], 0.2)
        d = make_daemon(bind)
        d._do_action = Mock()

        self.tap(d, 1.0)
        d._do_action.assert_called_once_with("paste", "rightalt", "tap")
        self.assertEqual(d._pending_tap, {})
        self.clock.now = 1.5
        d._expire_pending_taps(self.clock.now)
        d._do_action.assert_called_once()

    def test_realtime_hold_with_copy_double_tap(self):
        d = make_daemon(parse_bind(hold="realtime_send"))
        d._start_record = Mock(return_value=True)
        self.press(d)
        self.clock.advance(0.26)
        d._expire_pending_holds(self.clock.now, [FakeDevice(True)])
        d._start_record.assert_called_once_with(key="rightalt", mode="hold",
                                                realtime=True, autosend=False)
        self.release(d)
        assert not d._pending_tap

    def test_single_tap_deferred_only_until_window_expires(self):
        d = make_daemon(parse_bind())
        d._do_action = Mock()
        self.tap(d, 1.0)  # release at 1.03 -> deadline 1.23
        d._do_action.assert_not_called()
        self.assertAlmostEqual(d._pending_tap[CODE].deadline, 1.23)

        self.clock.now = 1.229
        d._expire_pending_taps(self.clock.now)
        d._do_action.assert_not_called()
        self.clock.now = 1.23
        d._expire_pending_taps(self.clock.now)
        d._do_action.assert_called_once_with("paste", "rightalt", "tap")

    def test_double_tap_starts_and_stops_toggle_without_autosend(self):
        bind = parse_bind()
        d = make_daemon(bind)
        started, finished = [], []

        def start(*, key=None, mode=None, autosend=False, **kwargs):
            started.append((key, mode, autosend))
            d.view = daemon.CaptureView(1, "recording", "key", self.clock.now, key, mode)
            return True

        def finish(*, autosend=False, **kwargs):
            finished.append(autosend)
            d.view = daemon.CaptureView()

        d._start_record = start
        d._finish_record = finish
        send = Mock()
        with patch.object(daemon, "TAP_STOP_SILENCE", 0), \
                patch.object(daemon, "STOP_GUARD", 0), \
                patch.object(daemon, "send_keys", send):
            # First double tap starts mode=toggle with autosend disabled.
            self.tap(d, 2.0)            # first short tap, release 2.03
            self.clock.now = 2.10       # second press inside window
            self.press(d)
            self.assertEqual(started, [("rightalt", "toggle", False)])
            self.assertTrue(d.view.recording and d.view.mode == "toggle")
            self.clock.now = 2.12
            self.release(d)
            # Waiting past the window must not produce a stray single paste.
            self.clock.now = 2.60
            d._expire_pending_taps(2.60)
            self.assertEqual(d._pending_tap, {})
            self.assertEqual(started, [("rightalt", "toggle", False)])

            # Second double tap stops the existing toggle recording, still no send.
            self.tap(d, 3.0)
            self.clock.now = 3.10
            self.press(d)
            self.clock.now = 3.12
            self.release(d)
            self.assertFalse(d.view.recording)
            self.assertEqual(finished, [False])
            self.assertEqual(len(started), 1)
            send.assert_not_called()
            self.clock.now = 3.60
            d._expire_pending_taps(3.60)
            send.assert_not_called()

    def test_rightalt_single_tap_stops_copy_toggle_without_paste(self):
        d = make_daemon(parse_bind(hold="realtime_send"))
        d.view = daemon.CaptureView(7, "recording", "key", 1., "rightalt", "toggle")
        d._finish_record = Mock()
        d._do_action = Mock()
        with patch.object(daemon, "STOP_GUARD", .6):
            self.tap(d, 1.1)
            self.clock.now = 1.4
            d._expire_pending_taps(self.clock.now)
            d._finish_record.assert_not_called()
            self.tap(d, 2.)
            self.clock.now = 2.3
            d._expire_pending_taps(self.clock.now)
            d._expire_pending_taps(3.)
        d._finish_record.assert_called_once_with(generation=7, reason="tap")
        d._do_action.assert_not_called()

    def test_stop_on_press_even_when_held_and_swallow_second_click(self):
        d = make_daemon(parse_bind(hold="realtime_send"))
        d.view = daemon.CaptureView(7, "recording", "key", 1., "rightalt", "toggle")
        d._do_action = Mock()
        d._finish_record = Mock(side_effect=lambda **kw: setattr(d, "view", daemon.CaptureView(7)))
        self.clock.now = 2.
        d._key_down[CODE] = 2.  # run() registers the down before dispatch
        self.press(d)
        d._finish_record.assert_called_once_with(generation=7, reason="tap")
        self.clock.now = 2.4
        d._expire_pending_holds(2.4, [FakeDevice(True)])
        self.release(d)
        self.tap(d, 2.5)
        d._expire_pending_taps(3.)
        d._do_action.assert_not_called()
        self.tap(d, 3.1)
        d._expire_pending_taps(3.4)
        d._do_action.assert_called_once_with("paste", "rightalt", "tap")

    def test_double_tap_reuses_toggle_lifecycle_for_playback(self):
        bind = parse_bind(tap="", hold="", double_tap="playback")
        d = make_daemon(bind)
        starts, finishes = [], []

        def start(*args, **kwargs):
            starts.append((args, kwargs))
            d.view = daemon.CaptureView(1, "recording", "key", self.clock.now, "rightalt", "toggle")
            return True

        d._start_record = start
        d._finish_record = lambda **kwargs: (finishes.append(kwargs),
                                              setattr(d, "view", daemon.CaptureView()))
        self.tap(d, 1.0)
        self.clock.now = 1.10
        self.press(d)
        self.clock.now = 1.12
        self.release(d)
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0][0][0], "rightalt")
        self.assertEqual(starts[0][0][1], "toggle")
        self.assertEqual(starts[0][1].get("playback"), True)

        self.tap(d, 2.0)
        self.clock.now = 2.10
        self.press(d)
        self.clock.now = 2.12
        self.release(d)
        self.assertFalse(d.view.recording)
        self.assertEqual(len(finishes), 1)
        self.assertEqual(len(starts), 1)

    def test_hold_preserved_with_double_tap_configured(self):
        d = make_daemon(parse_bind())
        d._do_action = Mock()
        device = FakeDevice(True)
        self.clock.now = 1.0
        self.press(d)
        self.clock.now = 1.249
        d._expire_pending_holds(self.clock.now, [device])
        d._do_action.assert_not_called()
        self.clock.now = 1.25
        d._expire_pending_holds(self.clock.now, [device])
        d._do_action.assert_called_once_with("record", "rightalt", "hold")
        self.clock.now = 1.4
        self.release(d)
        d._do_action.assert_called_once()
        self.assertEqual(d._pending_tap, {})

    def test_double_tap_window_boundary(self):
        d = make_daemon(parse_bind(double_tap_window=0.15))
        d._do_action = Mock()
        # release at 1.03 -> deadline 1.18. Just inside is a double tap.
        self.tap(d, 1.0)
        self.clock.now = 1.179
        self.press(d)
        d._do_action.assert_called_once_with("record", "rightalt", "toggle")
        self.release(d)

        # A press exactly at the deadline is too late: single tap fires first,
        # then this press starts a fresh gesture.
        d = make_daemon(parse_bind(double_tap_window=0.15))
        d._do_action = Mock()
        self.tap(d, 1.0)  # deadline 1.18
        self.clock.now = 1.18
        self.press(d)
        d._do_action.assert_called_once_with("paste", "rightalt", "tap")
        self.clock.now = 1.19
        self.release(d)  # arm another deferred single tap, no new action yet
        d._do_action.assert_called_once()

    def test_ambiguous_tap_then_hold_commits_double_tap(self):
        d = make_daemon(parse_bind())
        d._do_action = Mock()
        device = FakeDevice(True)
        self.tap(d, 1.0)       # pending single tap until 1.23
        self.clock.now = 1.10  # second press inside the window
        self.press(d)
        d._do_action.assert_called_once_with("record", "rightalt", "toggle")
        # Holding that second press past both thresholds must not fire hold,
        # and releasing it must not fire single tap.
        self.clock.now = 1.50
        d._expire_pending_holds(self.clock.now, [device])
        d._expire_pending_taps(self.clock.now)
        self.clock.now = 1.60
        self.release(d)
        d._do_action.assert_called_once_with("record", "rightalt", "toggle")

    def test_tap_then_hold_after_window_is_tap_then_normal_hold(self):
        d = make_daemon(parse_bind())
        d._do_action = Mock()
        device = FakeDevice(True)
        self.tap(d, 1.0)  # pending until 1.23
        self.clock.now = 1.23
        d._expire_pending_taps(self.clock.now)
        d._do_action.assert_called_once_with("paste", "rightalt", "tap")
        self.clock.now = 1.26
        self.press(d)  # new gesture; hold deadline 1.51
        self.clock.now = 1.51
        d._expire_pending_holds(self.clock.now, [device])
        self.assertEqual(d._do_action.call_args_list, [
            call("paste", "rightalt", "tap"),
            call("record", "rightalt", "hold"),
        ])
        self.clock.now = 1.7
        self.release(d)
        self.assertEqual(d._do_action.call_count, 2)

    def test_rapid_repeated_gestures_do_not_leak_deferred_taps(self):
        d = make_daemon(parse_bind())
        d._do_action = Mock()
        # Double tap #1.
        self.tap(d, 1.0)
        self.clock.now = 1.10
        self.press(d)
        self.clock.now = 1.11
        self.release(d)
        # Immediate double tap #2 with no single-tap leak.
        self.tap(d, 1.20)
        self.clock.now = 1.30
        self.press(d)
        self.clock.now = 1.31
        self.release(d)
        self.clock.now = 2.0
        d._expire_pending_taps(2.0)
        self.assertEqual(d._do_action.call_args_list, [
            call("record", "rightalt", "toggle"),
            call("record", "rightalt", "toggle"),
        ])
        # A triple tap is one double tap plus a fresh deferred single tap.
        self.tap(d, 2.1)
        self.clock.now = 2.20
        self.press(d)
        self.clock.now = 2.21
        self.release(d)
        self.tap(d, 2.25)  # third press/release starts a new pending tap
        self.assertEqual(d._do_action.call_count, 3)
        self.clock.now = 2.48
        d._expire_pending_taps(2.48)
        self.assertEqual(d._do_action.call_args_list[-1],
                         call("paste", "rightalt", "tap"))

    def test_stale_deferred_tap_is_canceled_or_dropped(self):
        # Recognized double tap cancels the first tap.
        d = make_daemon(parse_bind())
        d._do_action = Mock()
        self.tap(d, 1.0)
        self.clock.now = 1.10
        self.press(d)
        self.release(d)
        self.clock.now = 2.0
        d._expire_pending_taps(2.0)
        d._do_action.assert_called_once_with("record", "rightalt", "toggle")

        # Shutdown clears any deferred tap.
        d = make_daemon(parse_bind())
        d._do_action = Mock()
        self.tap(d, 1.0)
        self.assertIn(CODE, d._pending_tap)
        d.shutdown()
        self.assertEqual(d._pending_tap, {})
        d._expire_pending_taps(2.0)
        d._do_action.assert_not_called()

        # A binding removed before expiry does not fire a stale action.
        d = make_daemon(parse_bind())
        d._do_action = Mock()
        self.tap(d, 1.0)
        d._code_to_bind.clear()
        self.clock.now = 2.0
        d._expire_pending_taps(2.0)
        d._do_action.assert_not_called()

        # Wake-stop press consumes the gesture and clears its pending tap.
        d = make_daemon(parse_bind())
        d._do_action = Mock()
        d._finish_record = Mock()
        self.tap(d, 1.0)
        d.view = daemon.CaptureView(7, "recording", "wake")
        self.clock.now = 1.10
        self.press(d)
        d._finish_record.assert_called_once_with(generation=7, reason="wake_key")
        self.clock.now = 2.0
        d._expire_pending_taps(2.0)
        d._do_action.assert_not_called()

    def test_orphan_release_and_unpolled_long_press_cannot_arm(self):
        for hold in ("record", ""):
            d = make_daemon(parse_bind(hold=hold))
            d._do_action = Mock()
            self.release(d)
            self.assertFalse(d._pending_tap)
            self.tap(d, 1.0, hold=0.25)
            self.assertFalse(d._pending_tap)
            self.tap(d, 1.4, hold=0.26)
            self.assertFalse(d._pending_tap)
            d._do_action.assert_not_called()

    def test_hold_deadline_and_release_stop_once(self):
        d = make_daemon(parse_bind())
        d._start_record = Mock(return_value=True)
        d._finish_record = Mock()
        self.press(d)
        self.assertAlmostEqual(d._gesture_timeout(1.24, .05), .01)
        self.clock.now = 1.25
        d._expire_pending_holds(self.clock.now, [FakeDevice(True)])
        d._start_record.assert_called_once_with(
            key="rightalt", mode="hold", autosend=False)
        d.view = daemon.CaptureView(1, "recording", "key", 1., "rightalt", "hold")
        self.release(d)
        self.release(d)
        d._finish_record.assert_called_once()
        self.assertFalse(d._pending_tap)

    def test_stale_session_or_binding_cannot_fire_or_pair(self):
        for change in ("binding", "generation", "finished"):
            for pair in (False, True):
                with self.subTest(change=change, pair=pair):
                    d = make_daemon(parse_bind())
                    d._do_action = Mock()
                    if change == "finished":
                        d.view = daemon.CaptureView(0, "recording")
                    self.tap(d, 1.)
                    if change == "binding":
                        d._binding_for(CODE)["tap"] = "record_send"
                    elif change == "generation":
                        d.view = daemon.CaptureView(1)
                    else:
                        d.view = daemon.CaptureView()
                    if pair:
                        self.clock.now = 1.12
                        self.press(d)
                    d._expire_pending_taps(2.)
                    self.assertFalse(d._pending_tap)
                    d._do_action.assert_not_called()

    def test_deferred_playback_tap_stops_only_its_session(self):
        d = make_daemon(parse_bind(hold="", tap="playback"))
        d.view = daemon.CaptureView(4, "recording", "key", 0., "rightalt", "tap")
        d._finish_record = Mock()
        d._do_action = Mock()
        with patch.object(daemon, "STOP_GUARD", 0):
            self.tap(d, 1.)
            d._expire_pending_taps(1.24)
        d._finish_record.assert_called_once_with(generation=4)
        d._do_action.assert_not_called()

    def test_double_tap_config_validation(self):
        bind = parse_bind(double_tap="record", double_tap_window=0.35)
        self.assertEqual(bind["double_tap"], "record")
        self.assertEqual(bind["double_tap_window"], 0.35)
        with self.assertRaises(SystemExit):
            parse_bind(double_tap="bogus")
        with self.assertRaises(SystemExit):
            parse_bind(double_tap=False)
        for bad in (True, "0.2", 0, -0.1, 5.1, "nope", float("nan"), float("inf")):
            with self.subTest(window=bad), self.assertRaises(SystemExit):
                parse_bind(double_tap_window=bad)
        with self.assertRaises(SystemExit):
            parse_bind(toggle="record", double_tap="record")

    def test_queued_events_keep_their_spacing_and_debounce(self):
        d = make_daemon(parse_bind())
        d._do_action = Mock()
        dev = Mock()
        events = []
        for stamp, value in [(10., 1), (10.03, 0), (10.04, 1), (10.05, 0),
                             (10.4, 1), (10.43, 0), (10.51, 1), (10.55, 0)]:
            event = Mock(type=1, value=value, code=CODE)
            event.timestamp.return_value = stamp
            events.append(event)
        dev.read.return_value = events

        class StopLoop(Exception):
            pass

        with (patch.object(daemon, "KEY_BINDINGS", [parse_bind()]),
              patch.object(daemon, "KEY_DEBOUNCE", .05),
              patch.object(daemon, "WAKEWORD_ENABLED", False),
              patch.object(daemon, "_write_state"),
              patch.object(daemon, "_watch_devices", return_value=[dev]),
              patch.object(daemon.time, "time", return_value=11.),
              patch.object(daemon.select, "select",
                           side_effect=[([dev], [], []), StopLoop])):
            with self.assertRaises(StopLoop):
                d.run()
        self.assertEqual(d._do_action.call_args_list, [
            call("paste", "rightalt", "tap"),
            call("record", "rightalt", "toggle"),
        ])
        self.assertFalse(d._pending_tap)

    def test_double_tap_only_binding_and_loop_deadline(self):
        bind = parse_bind(tap="", hold="", double_tap="record",
                          double_tap_window=0.15)
        d = make_daemon(bind)
        d._do_action = Mock()
        self.tap(d, 1.0)  # release 1.03 -> deadline 1.18, no tap action
        self.assertIn(CODE, d._pending_tap)
        self.clock.now = 1.15
        self.press(d)
        d._do_action.assert_called_once_with("record", "rightalt", "toggle")
        self.clock.now = 1.17
        self.release(d)

        # Run loop must wake at the deferred deadline even with no input.
        d = make_daemon(parse_bind())
        d._arm_pending_tap(CODE, 1.0, d._binding_for(CODE))
        d._do_action = Mock()
        dev = Mock()
        dev.read.return_value = []
        class StopLoop(Exception):
            pass
        def poll(devices, writes, errors, timeout):
            if self.clock.now < 1.20:
                self.assertAlmostEqual(timeout, 0.03)
                self.clock.now = 1.20  # deadline elapses while idle
                return [], [], []
            raise StopLoop
        with patch.object(daemon, "KEY_BINDINGS", [parse_bind()]), \
                patch.object(daemon, "WAKEWORD_ENABLED", False), \
                patch.object(daemon, "_write_state"), \
                patch.object(daemon, "_watch_devices", return_value=[dev]), \
                patch.object(daemon.select, "select", poll):
            with self.assertRaises(StopLoop):
                d.run()
        d._do_action.assert_called_once_with("paste", "rightalt", "tap")


if __name__ == "__main__":
    unittest.main()
