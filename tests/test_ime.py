"""Synthetic IME transactions, no compositor or personal clipboard."""
import os
import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import ime, realtime
from shipboard.editable import Range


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

# Exercise the real protocol ordering and Range checks together, including
# clients that acknowledge requests before showing the committed text.

with (patch.dict(os.environ, SHIPBOARD_REALTIME_IME="1"),
      patch.object(realtime, "focus", return_value=(7, 42)) as focus,
      patch.object(ime, "connect") as connect,
      patch.object(realtime, "Editor") as factory,
      patch.object(realtime, "copy_to_clipboard")):
    for case in ("sent", "echo", "no_edit", "wrong_caret", "field", "window",
                 "cancel", "failed_sync", "lost", "sensitive", "context",
                 "unverified", "activate_error", "reflected", "late_cancel", "late_field"):
        events = []
        client = connect.return_value = context()
        client.event(2, ime.string(b"LR") + ime.words(1, 1))
        field = Mock()
        field.snapshot.return_value = ("LR", 1)
        owned = Range(field)
        editor = factory.return_value = Mock()

        def verify(text):
            events.append("verify" if text else "pin")
            if case == "unverified":
                raise RuntimeError("No accessible")
            owned.check(text)

        def activate():
            events.append("activate")
            if case == "activate_error":
                raise RuntimeError("Unknown outcome")

        editor.verify.side_effect = verify
        editor.enter.side_effect = lambda text: owned.replace(text, None)
        field.enter.side_effect = activate
        focus.return_value = (7, 42)
        out = realtime.Output(ime_enter=True)
        out.preview("draft")
        editor.enter.assert_not_called()
        if case == "reflected":
            field.snapshot.return_value = ("LяR", 2)
        client.send.side_effect = lambda obj, op, args: events.append(
            {1: "clear", 0: "string", 3: "commit"}[op])

        def sync():
            events.append("sync")
            if events[-2] == "verify":
                if case == "late_cancel":
                    out.cancel.set()
                if case == "late_field":
                    field.snapshot.side_effect = RuntimeError("Lost focus")
            if events[-2] != "commit":
                return
            if case == "failed_sync":
                raise OSError("Disconnected")
            if case != "no_edit":
                field.snapshot.return_value = ("LяR", 1 if case == "wrong_caret" else 2)
            if case == "field":
                field.snapshot.side_effect = RuntimeError("Lost focus")
            if case == "window":
                focus.return_value = (8, 42)
            if case == "cancel":
                out.cancel.set()
            if case == "lost":
                client.event(1, b"")
            if case == "sensitive":
                client.event(4, ime.words(0, 8))
            if case in ("echo", "context"):
                text = "LяR" if case == "echo" else "LяX"
                client.event(2, bytearray(ime.string(text.encode()) + ime.words(3, 3)))

        client.sync.side_effect = sync
        assert out.finish("я", True) == (case in ("sent", "echo")), case
        assert not out.finish("я", True)
        assert events.count("commit") == events.count("string") == 1
        assert events.count("activate") == int(case in ("sent", "echo", "activate_error")), case
        if case in ("sent", "echo"):
            assert events == ["pin", "pin", "sync", "clear", "string", "commit", "sync",
                              "verify", "sync", "activate"]
        editor.replace.assert_not_called()
        editor.close.assert_called_once()
