"""Replay early edits and commit-only events without a model or desktop."""
import json
import os
import runpy
import sys
from itertools import count
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import latency, realtime, tinyasr

assert latency.enabled("fixture") is None
lines = []
trace = latency.Trace("fixture", clock=count(0, 1000000).__next__, sink=lines.append)


def event(kind, text):
    words = [{"text": w} for w in text.split()]
    return json.dumps([dict(type=kind, words=words, open=words, tail=[])])


first = "secret one two three four five"
revision = "private one two three four five"
model = Mock()
model.push.side_effect = [
    event("partial", first), event("partial", first),
    event("partial", revision), event("partial", revision),
    event("commit", revision), event("replace", first), "[]", event("secret", first)]
model.finish.return_value = event("replace", revision)
stream = tinyasr.Stream(model, 1)
stream.timing = trace
with (patch.dict(sys.modules, numpy=MagicMock()),
      patch.object(realtime, "focus", return_value=("secret", 42)),
      patch.object(realtime, "copy_to_clipboard") as copy,
      patch.object(realtime, "Editor") as editor):
    output = realtime.Output()
    output.timing = trace
    for seq in range(1, 9):
        stream.seq = output.seq = seq
        draft = stream.update(b"secret", floating=True)
        if seq <= 4:
            output.preview(draft)
        elif seq in (5, 6):
            assert draft == (revision if seq == 5 else first)
        else:
            assert draft is None
    assert output.finish(stream.update(), False)
    assert editor.return_value.replace.call_count == 3
    copy.assert_called_with(revision)

assert lines[0].endswith("us=1000 frame=1 stage=push")
assert lines[1].endswith("us=2000 frame=1 stage=pushed")
assert any("frame=3 stage=rendered" in line for line in lines)
assert any("frame=5 stage=commit" in line for line in lines)
assert any("frame=6 stage=replace" in line for line in lines)
assert not any("secret" in line or "private" in line for line in lines)
trace.remaining = 1
trace.mark("push")
trace.mark("pushed")
assert lines[-1].endswith("stage=push")

# Hold the preview worker to make coalescing deterministic.
lines.clear()
trace.remaining = 20
with patch.object(realtime, "focus", return_value=(7, 42)):
    output = realtime.Output()
    output.timing = trace
    output.worker = Mock()
    output.submit("secret", 10)
    output.submit("private", 11)
    output.close()
assert [line.split("stage=")[1] for line in lines] == [
    "submitted", "coalesced", "submitted", "skip_closing"]
assert "frame=10" in lines[1] and "frame=11" in lines[-1]

# Pauses are not EOF. Empty revisions retract a tail, silence has no callback.
model = Mock()
model.push.side_effect = [
    event("partial", "draft"), event("partial", ""), "[]",
    event("commit", "first"), "[]", event("partial", "again"),
    json.dumps(json.loads(event("commit", "second")) + json.loads(event("partial", ""))),
    event("replace", "corrected"), event("replace", ""), "[]",
    json.dumps(json.loads(event("commit", "last")) + json.loads(event("partial", "word")))]
model.finish.return_value = event("commit", "word")
from contextlib import nullcontext

model.session.return_value = nullcontext(tinyasr.Stream(model, 1))
engine = tinyasr.Engine(Path("."), "ru")
engine.model = model
seen = []
with patch.dict(sys.modules, numpy=MagicMock()):
    worker = tinyasr.Recognition(engine, seen.append)
    worker.start()
    for _ in range(11):
        worker.feed(bytes(2560))
    assert worker.finish() == "last word"
assert seen == ["draft", "", "first", "first again", "first second", "corrected", "", "last word"]
model.finish.assert_called_once()

# Offscreen Qt does not isolate a separate Wayland input-method socket.

qt = MagicMock()
qt.QPlainTextEdit = object
with patch.dict(sys.modules, {"PyQt6.QtCore": qt, "PyQt6.QtWidgets": qt}):
    replay = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                "contrib/tinyasr/latency.py"))["replay"]
with (patch.dict(os.environ, SHIPBOARD_REALTIME_IME="1"),
      patch.object(realtime.ime, "connect", side_effect=AssertionError("Desktop IME")),
      patch.object(realtime, "focus", return_value=(1, 1)),
      patch.object(realtime, "Editor") as editor,
      patch.object(realtime, "copy_to_clipboard"),
      patch.object(tinyasr, "Recognition") as recognition,
      patch("time.sleep")):
    recognition.return_value.finish.return_value = "result"
    replay(Mock(), Mock(), b"")
    editor.return_value.replace.assert_called_once_with("", "result")
