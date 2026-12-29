import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import realtime

with (patch.object(realtime, "focus", return_value=7) as focus,
      patch.object(realtime, "send_keys") as keys,
      patch.object(realtime, "copy_to_clipboard") as copy):
    for outcome in ("sent", "changed", "revised"):
        keys.reset_mock()
        copy.reset_mock()
        focus.return_value = 7
        out = realtime.Output()
        for word in ("five", "six", "eight"):
            out.preview("one two three four " + word)
        assert keys.called and not keys.call_args.kwargs["enter"]
        out.preview("temporary revision with a different beginning")
        out.preview("temporary revision with a different beginning")
        assert not out.blocked
        if outcome == "changed":
            focus.return_value = 8
        final = "new text" if outcome == "revised" else "one two three four seven"
        assert out.finish(final, True) == (outcome == "sent")
        assert copy.call_args.args == (final,)
        if outcome == "sent":
            assert "".join(c.args[0] for c in copy.call_args_list[:-1]) == final
            assert keys.call_count == 2 and keys.call_args.kwargs["enter"]
        else:
            assert keys.call_count == 1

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
with patch.object(realtime, "focus", return_value=7):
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
