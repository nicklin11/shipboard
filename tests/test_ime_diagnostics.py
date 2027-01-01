"""Privacy-preserving diagnostics for IME realtime failures (no transcript content)."""
import os
import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import daemon, ime, realtime


def context():
    client = ime.Preedit(Mock())
    client.event(0, b"")  # activate
    client.event(5, b"")  # done
    client.sync = Mock()
    client.send = Mock()
    return client


# Deactivate mid-hold: reason is reported, preedit is not cleared on close.
client = context()
client.event(2, ime.string(b"hi") + ime.words(2, 2))
client.update("draft")
client.event(1, b"")  # deactivate
try:
    client.update("next")
except OSError as exc:
    assert "deactivate" in str(exc)
else:
    raise AssertionError("deactivate not detected")
assert client.reason == "deactivate"
assert client.lost is True
client.send.reset_mock()
client.close()
# No set_preedit_string/commit/commit_string should be sent after lost context.
assert client.send.call_args_list == []
client.sock.close.assert_called_once()

# Surrounding text change: reason is reported, close does not erase preedit.
client = context()
client.event(2, ime.string(b"ab") + ime.words(2, 2))
client.update("draft")
client.event(2, ime.string(b"axb") + ime.words(3, 3))  # text changed
try:
    client.update("next")
except OSError as exc:
    assert "surrounding_text_changed" in str(exc)
else:
    raise AssertionError("context change not detected")
assert client.reason == "surrounding_text_changed"
assert client.changed is True
client.send.reset_mock()
client.close()
assert client.send.call_args_list == []
client.sock.close.assert_called_once()

# Selection change is also a blocking reason.
client = context()
client.event(2, ime.string(b"ab") + ime.words(1, 2))
try:
    client.update("draft")
except OSError as exc:
    assert "surrounding_text_selection" in str(exc)
else:
    raise AssertionError("selection not detected")
assert client.reason == "surrounding_text_selection"

# Output captures IME reason without exposing transcript.
with (patch.dict(os.environ, SHIPBOARD_REALTIME_IME="1"),
      patch.object(realtime, "focus", return_value=(7, 42)),
      patch.object(ime, "connect") as connect,
      patch.object(realtime, "copy_to_clipboard") as copy):
    client = connect.return_value = context()
    out = realtime.Output()
    out.preview("hello")
    client.event(1, b"")  # deactivate mid-hold
    out.preview("world")
    assert out.blocked is True
    assert out.failure_reason == "ime:deactivate"
    diag = out.diagnostics()
    assert "backend=ime" in diag
    assert "ime_reason=deactivate" in diag
    assert "failure=ime:deactivate" in diag
    assert "blocked=1" in diag
    # No transcript content in diagnostics.
    assert "hello" not in diag and "world" not in diag
    copy.reset_mock()
    sent = out.finish("final text", False)
    assert sent is False
    copy.assert_called_once_with("final text")
    # After close/finish, diagnostics still available.
    diag2 = out.diagnostics()
    assert "ime_reason=deactivate" in diag2
    # Close must not have tried to clear preedit on a lost context.
    clears = [c.args for c in client.send.call_args_list if c.args[1] == 1
              and c.args[2] == ime.string(b"") + ime.words(0, 0)]
    assert clears == []

# Focus mismatch blocks safely and does not clear IME preedit.
with (patch.dict(os.environ, SHIPBOARD_REALTIME_IME="1"),
      patch.object(realtime, "focus", return_value=(7, 42)) as focus,
      patch.object(ime, "connect") as connect,
      patch.object(realtime, "copy_to_clipboard")):
    client = connect.return_value = context()
    out = realtime.Output()
    out.preview("hello")
    focus.return_value = (9, 99)
    out.preview("world")
    assert out.failure_reason == "focus_mismatch"
    assert client.changed is True  # marked unsafe so close won't clear
    assert client.reason == "focus_mismatch"
    client.send.reset_mock()
    out.close()
    clears = [c.args for c in client.send.call_args_list if c.args[1] == 1
              and c.args[2] == ime.string(b"") + ime.words(0, 0)]
    assert clears == []

# Daemon completion trace includes realtime diagnostics (no transcript).
d = daemon._Daemon()
tmp = Path(os.environ.get("TMPDIR", "/tmp")) / f"shipboard-ime-diag-{os.getpid()}"
tmp.mkdir(exist_ok=True)
wav = tmp / "rec.wav"
# minimal wav header + silence
import wave, io
buf = io.BytesIO()
with wave.open(buf, "wb") as wf:
    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(16000)
    wf.writeframes(b"\x00\x00" * 1600)
wav.write_bytes(buf.getvalue())

class FakeProc:
    error = None
    def poll(self):
        return 0

class FakeRecognition:
    def finish(self):
        return "hello world"
    def cancel(self):
        pass

with (patch.dict(os.environ, SHIPBOARD_REALTIME_IME="1"),
      patch.object(realtime, "focus", return_value=(7, 42)),
      patch.object(ime, "connect") as connect,
      patch.object(realtime, "copy_to_clipboard"),
      patch.object(daemon, "KEEP_AUDIO_DIR", None),
      patch.object(daemon, "_notify")):
    client = connect.return_value = context()
    out = realtime.Output()
    # Simulate mid-hold deactivate before final.
    client.event(1, b"")
    session = daemon._Recording(
        "key", "hold", "rightalt", False, 0.0, FakeProc(), tmp,
        open(os.devnull), "diag-session", None, False,
        FakeRecognition(), out, None, None)
    traces = []
    object.__setattr__(session, 'trace', lambda msg: traces.append(msg))
    d._process(session, 5.0)
    assert any("ime_reason=deactivate" in msg and "failure=ime:deactivate" in msg for msg in traces), traces
    assert not any("hello world" in msg for msg in traces)



def test_ime_exception_message_is_private():
    with (patch.object(realtime, "focus", return_value=(7, 42)),
          patch.object(realtime, "DRY_RUN", False),
          patch.dict("os.environ", {"SHIPBOARD_REALTIME_IME": "1"}),
          patch.object(realtime.ime, "connect") as connect):
        client = connect.return_value
        client.reason = None
        out = realtime.Output()
        assert out.render("draft")
        client.update.side_effect = OSError("private")
        assert not out.render("revision")
        out.close()
        assert "private" not in out.diagnostics()
        assert "previews=1" in out.diagnostics()


def test_context_diagnostics_preserve_block():
    for text, pos, label in [(b"abc", 2, "cursor"), (b"aXYZbc", 4, "draft_inserted"),
                             (b"xXYZ", 4, "draft_suffix"), (b"", 0, "empty"),
                             (b"axc", 1, "same_cursor"), (b"def", 3, "other")]:
        client = context()
        client.event(2, ime.string(b"abc") + ime.words(1, 1))
        client.update("XYZ")
        client.event(2, bytearray(ime.string(text) + ime.words(pos, pos)))
        assert client.changed and client.context_change == label
        assert client.reason == "surrounding_text_changed"
        client.send.reset_mock()
        client.close()
        client.send.assert_not_called()


def test_revision_diagnostics_with_wire_context():
    for revision, kind in [("abc", "append"), ("xyz", "replace")]:
        with (patch.object(realtime, "focus", return_value=(7, 42)),
              patch.object(realtime, "DRY_RUN", False),
              patch.dict(os.environ, SHIPBOARD_REALTIME_IME="1"),
              patch.object(ime, "connect") as connect):
            client = connect.return_value = context()
            out = realtime.Output()
            client.event(2, bytearray(ime.string(b"") + ime.words(0, 0)))
            assert out.render("ab")
            assert out.render(revision)
            client.send.reset_mock()
            client.event(2, bytearray(ime.string(revision.encode()) + ime.words(3, 3)))
            assert not out.render("different")
            out.close()
            client.send.assert_not_called()
            diag = out.diagnostics()
            assert f"last_preview={kind}" in diag and "attempt=replace" in diag
            assert "change=draft_inserted" in diag and "blocked=1" in diag
            assert revision not in diag and "different" not in diag


def test_revision_trail_records_successful_and_blocked_append():
    with (patch.object(realtime, "focus", return_value=(7, 42)),
          patch.object(realtime, "DRY_RUN", False),
          patch.dict(os.environ, SHIPBOARD_REALTIME_IME="1"),
          patch.object(ime, "connect") as connect,
          patch.object(realtime, "copy_to_clipboard")):
        client = connect.return_value = context()
        out = realtime.Output()
        client.event(2, bytearray(ime.string(b"") + ime.words(0, 0)))
        assert out.render("ab")
        assert out.render("abc")
        client.event(3, ime.words(0))
        client.event(2, bytearray(ime.string(b"abc") + ime.words(3, 3)))
        client.event(5, b"")
        assert not out.render("abcd")
        diag = out.diagnostics()
        for token in (
            "rev_ok=I1A1R0F0",
            "rev_fail=I0A1R0F0",
            "ctx_cause=im",
            "ctx_im_insert",
            "req_initial",
            "rev_initial_ok",
            "req_append",
            "rev_append_ok",
            "rev_append_fail",
        ):
            assert token in diag, (token, diag)
        assert "ab" not in diag and "abc" not in diag and "abcd" not in diag
        out.close()
        assert "rev_append_fail" in out.diagnostics()


def test_revision_trail_records_external_replacement_block():
    with (patch.object(realtime, "focus", return_value=(7, 42)),
          patch.object(realtime, "DRY_RUN", False),
          patch.dict(os.environ, SHIPBOARD_REALTIME_IME="1"),
          patch.object(ime, "connect") as connect,
          patch.object(realtime, "copy_to_clipboard")):
        client = connect.return_value = context()
        out = realtime.Output()
        client.event(2, bytearray(ime.string(b"") + ime.words(0, 0)))
        assert out.render("abc")
        assert out.render("xyz")
        client.event(3, ime.words(1))
        client.event(2, bytearray(ime.string(b"external") + ime.words(0, 0)))
        client.event(5, b"")
        assert not out.render("new")
        diag = out.diagnostics()
        for token in (
            "rev_ok=I1A0R1F0",
            "rev_fail=I0A0R1F0",
            "ctx_cause=other",
            "ctx_other_samepos",
            "rev_replace_ok",
            "rev_replace_fail",
        ):
            assert token in diag, (token, diag)
        assert "abc" not in diag and "xyz" not in diag
        assert "external" not in diag and "new" not in diag
        out.close()


def test_text_change_cause_resets_after_done():
    client = context()
    client.event(2, bytearray(ime.string(b"") + ime.words(0, 0)))
    client.event(3, ime.words(1))
    client.event(2, bytearray(ime.string(b"external") + ime.words(0, 0)))
    client.event(5, b"")
    assert client.last_cause == "other"
    assert client.pending_cause is None
    assert "ctx_other_samepos" in client.trail


def test_anchor_echo():
    left, right = "я".encode(), b"R"
    pos = len(left)

    def report(client, text):
        client.event(2, bytearray(ime.string(text) + ime.words(pos, pos)))

    for case in ("echo", "late", "external", "missing", "unknown", "wrong_left", "wrong_right",
                 "stale", "partial", "duplicate", "break", "break_external", "selection", "sensitive", "lost"):
        client = context()
        if case != "late":
            report(client, left + right)
        client.event(5, b"")
        baseline = client.context
        client.update("old")
        draft = "новый🙂"
        client.update(draft)
        if case == "late":
            report(client, left + right)
            client.event(5, b"")
        text = left + draft.encode() + right
        report(client, {"wrong_left": b"xx" + text[pos:], "wrong_right": text[:-1] + b"!",
                        "break": left + b"\n" + right, "break_external": left + b"\n" + right,
                        "stale": left + b"old" + right}.get(case, text))
        if case == "duplicate":
            report(client, text)
        if case == "selection":
            client.event(2, ime.string(text) + ime.words(pos, 0))
        if case == "sensitive":
            client.event(4, ime.words(64, 0))
        if case == "lost":
            client.event(1, b"")
        if case != "missing":
            client.event(3, ime.words({"external": 1, "unknown": 2, "break_external": 1}.get(case, 0)))
        if case != "partial":
            client.event(5, b"")
        client.send.reset_mock()
        if case in ("echo", "break"):
            assert client.context == baseline and not client.changed
            assert "ctx_im_echo" in client.trail
            assert client.update(draft + " more")
            assert client.update("replacement")
            assert client.update("done", final=True)
        else:
            try:
                client.update("next")
            except OSError:
                pass
            else:
                raise AssertionError(case)
            client.close()
            client.send.assert_not_called()
            if case in ("external", "break_external"):
                assert client.last_cause == "other"
            if case == "break_external":
                assert client.context_change == "break_added"
        assert draft not in str(client.trail)


if __name__ == "__main__":
    test_ime_exception_message_is_private()
    test_context_diagnostics_preserve_block()
    test_revision_diagnostics_with_wire_context()
    test_revision_trail_records_successful_and_blocked_append()
    test_revision_trail_records_external_replacement_block()
    test_text_change_cause_resets_after_done()
    test_anchor_echo()
    print("ok")
