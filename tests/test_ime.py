"""Synthetic IME transactions, no compositor or personal clipboard."""
import os
import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import ime, realtime


def context():
    client = ime.Preedit(Mock())
    client.event(0, b"")
    client.event(5, b"")
    client.sync = Mock()
    client.send = Mock()
    return client


with (patch.dict(os.environ, SHIPBOARD_REALTIME_IME="1"),
      patch.object(realtime, "focus", return_value=(7, 42)) as focus,
      patch.object(ime, "connect") as connect,
      patch.object(realtime, "Editor") as editor,
      patch.object(realtime, "copy_to_clipboard") as copy):
    for case in ("sent", "enter", "cancel", "long", "lost", "focus", "password",
                 "pin", "hidden", "sensitive", "unavailable"):
        client = connect.return_value = context()
        out = realtime.Output()
        if case in ("password", "pin", "hidden", "sensitive"):
            client.event(4, ime.words({"hidden": 64, "sensitive": 128}.get(case, 0),
                                      {"password": 8, "pin": 9}.get(case, 0)))
        out.preview("привет")
        out.preview("")
        out.preview("🙂" * 1001)
        if client.sensitive:
            client.send.assert_not_called()
        else:
            assert client.send.call_args_list[-2].args == (
                6, 1, ime.string("🙂".encode() * 1000) + ime.words(4000, 4000))
        if case == "cancel":
            out.cancel.set()
        if case == "focus":
            focus.return_value = (8, 42)
        if case == "lost":
            client.event(1, b"")
            client.event(0, b"")
        if case == "unavailable":
            client.event(6, b"")
        text = "ю" * 2001 if case == "long" else "final"
        copy.reset_mock()
        assert out.finish(text, case == "enter") == (case == "sent")
        assert not out.finish(text, False)
        assert copy.call_count == int(case != "cancel")
        commits = [c.args for c in client.send.call_args_list if c.args[1] == 0]
        assert len(commits) == int(case in ("sent", "enter"))
        if case in ("cancel", "long"):
            assert client.send.call_args_list[-2].args == (6, 1, ime.string(b"") + ime.words(0, 0))
        focus.return_value = (7, 42)
        client.sock.close.assert_called_once()
    editor.assert_not_called()
    connect.return_value = None
    realtime.Output().close()
    editor.assert_called_once_with(42)

# Release or cancellation can arrive during the compositor round trip.
with (patch.dict(os.environ, SHIPBOARD_REALTIME_IME="1"),
      patch.object(realtime, "focus", return_value=(7, 42)),
      patch.object(ime, "connect") as connect,
      patch.object(realtime, "copy_to_clipboard")):
    for case in ("release", "cancel_preview", "cancel_final"):
        client = connect.return_value = context()
        out = realtime.Output()
        # Invoke the transition inside sync, before the first wire request.
        client.sync.side_effect = out.seal if case == "release" else out.cancel.set
        if case != "cancel_final":
            out.preview("late")
            client.sync.side_effect = None
        assert out.finish("final", False) == (case == "release")
        drafts = [c.args[2] for c in client.send.call_args_list if c.args[1] == 1]
        assert drafts == ([ime.string(b"") + ime.words(0, 0)] if case == "release" else [])
        assert sum(c.args[1] == 0 for c in client.send.call_args_list) == (case == "release")
        client.sock.close.assert_called_once()

# A context lost during bind must not redirect this utterance to AT-SPI.
with (patch.dict(os.environ, SHIPBOARD_REALTIME_IME="1", WAYLAND_DISPLAY="test",
                 XDG_RUNTIME_DIR="/tmp"),
      patch.object(realtime, "focus", return_value=(7, 42)),
      patch.object(ime.socket, "socket") as sock,
      patch.object(realtime, "Editor") as editor,
      patch.object(realtime, "copy_to_clipboard") as copy):
    def interrupted(client):
        client.event(0, b"")
        client.event(1, b"")
        return False

    with patch.object(ime.Preedit, "bind", interrupted):
        out = realtime.Output()
        assert not out.finish("final", True)
        editor.assert_not_called()
        copy.assert_called_once_with("final")
        sock.return_value.close.assert_called_once()

# Surrounding-text offsets are UTF-8 bytes. Identical reports are harmless.
for change in ("selection", "caret", "typing"):
    client = context()
    original = ime.string("яa".encode()) + ime.words(2, 2)
    client.event(2, original)
    client.update("draft")
    client.event(2, original)
    client.update("revision")
    client.event(2, {
        "selection": ime.string("яa".encode()) + ime.words(2, 3),
        "caret": ime.string("яa".encode()) + ime.words(3, 3),
        "typing": ime.string("яb".encode()) + ime.words(2, 2),
    }[change])
    client.send.reset_mock()
    try:
        client.update("final", True)
    except OSError:
        pass
    else:
        raise AssertionError(change)
    client.send.assert_not_called()
    client.close()
