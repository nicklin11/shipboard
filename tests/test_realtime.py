import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import realtime
from shipboard.editable import Range, focused_field


class Field:
    text = "L|R"
    caret = 1

    def snapshot(self):
        return self.text, self.caret

    def delete(self, start, end):
        self.text = self.text[:start] + self.text[end:]
        self.caret = start

    def insert(self, start, text):
        self.text = self.text[:start] + text + self.text[start:]
        self.caret = start + len(text)


with (patch.object(realtime, "focus", return_value=(7, 42)) as focus,
      patch.object(realtime, "Editor") as factory,
      patch.object(realtime, "copy_to_clipboard") as copy):
    for outcome in ("sent", "changed", "moved", "typed", "failed", "cancelled"):
        factory.reset_mock()
        copy.reset_mock()
        focus.return_value = (7, 42)
        field = Field()
        editor = factory.return_value
        editor.replace.side_effect = Range(field).replace
        out = realtime.Output()
        for draft in ["wrong", "right", "wrong", "Привет!", "а́", "🙃", "👩‍💻", "", "a   b",
                      *["исправлено " + "слово " * n for n in range(20)]]:
            out.preview(draft)
            assert field.text == "L" + realtime.clean(draft) + "|R"
        if outcome == "changed":
            focus.return_value = (8, 42)
        elif outcome == "moved":
            field.caret -= 1
        elif outcome == "typed":
            field.text += "!"
        elif outcome == "failed":
            editor.replace.side_effect = RuntimeError()
            out.preview("bad")
            editor.replace.reset_mock()
        elif outcome == "cancelled":
            out.cancel.set()
        before = field.text
        final = out.written if outcome == "sent" else "new text"
        assert out.finish(final, True) == (outcome == "sent")
        assert not out.finish(final, True)
        assert field.text == before
        if outcome == "cancelled":
            copy.assert_not_called()
        else:
            copy.assert_called_once_with(final)
        if outcome == "sent":
            editor.enter.assert_called_once_with(final)
        else:
            editor.enter.assert_not_called()
        if outcome == "failed":
            editor.replace.assert_not_called()

from io import BytesIO

from shipboard import config, tinyasr
from shipboard.live import model

assert config._compose_keywords({"wakeword_realtime": "real time"}) == "real time:realtime_send"
with (patch.object(config, "TINYASR_DIR", "/fixture"),
      patch.object(tinyasr, "Model") as factory):
    stream = factory.return_value.session.return_value.__enter__.return_value
    stream.words = ["one"]
    stream.update.side_effect = ["one two", "two three"]
    results = []
    model.stream_audio(BytesIO(bytes(5120)), "ru", lambda *args: results.append(args), "tinyasr")
    assert results == [("one", True), ("two", False), ("two three", True)]
    factory.return_value.close.assert_called_once()

# A blocked paste must leave recognition free to enqueue newer previews.
from threading import Event

started, release = Event(), Event()
with patch.object(realtime, "focus", return_value=None):
    out = realtime.Output()
    drafts = []

    def slow_preview(draft):
        drafts.append(draft)
        started.set()
        release.wait(2)

    out.preview = slow_preview
    out.submit("first")
    assert started.wait(1)
    for n in range(500):
        out.submit(str(n))
    assert out.pending == "499" and drafts == ["first"]
    release.set()
    out.close()
    assert not out.worker.is_alive()

assert realtime.clean("👩‍💻") == "👩‍💻"
with (patch.object(realtime, "focus", return_value=None),
      patch.object(realtime, "Editor") as factory,
      patch.object(realtime, "copy_to_clipboard") as copy):
    for dry in (False, True):
        with patch.object(realtime, "DRY_RUN", dry):
            out = realtime.Output()
            out.preview("early")
            assert not out.finish("final", True)
    factory.assert_not_called()
    copy.assert_called_once_with("final")

# Some toolkits change the role on an existing accessible object.

api = Mock()
desktop = api.get_desktop.return_value
desktop.get_child_count.return_value = 1
node = desktop.get_child_at_index.return_value
node.get_process_id.return_value = 42
node.get_role.return_value = api.Role.ENTRY
node.get_interfaces.return_value = ["EditableText", "Text"]
node.get_character_count.return_value = node.get_n_selections.return_value = 0
node.get_caret_offset.return_value = 0
api.Text.get_text.return_value = ""
owned = Range(focused_field(42, api))
node.get_role.return_value = api.Role.PASSWORD_TEXT
try:
    owned.replace("", "unsafe")
except RuntimeError:
    pass
else:
    raise AssertionError("Password field accepted")
node.insert_text.assert_not_called()
try:
    owned.replace("", None)
except RuntimeError:
    pass
else:
    raise AssertionError("Password field activated")
node.do_action.assert_not_called()
assert api.Text.get_text.call_count == 1
