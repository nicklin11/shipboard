"""Native event semantics and microphone delivery, without model downloads."""
import contextlib
import io
import sys
import tempfile
import time
import wave
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import audio, daemon, failed, tinyasr

native = Mock()
native.finish.return_value = b'[{"type":"commit","words":[{"text":"last"}]}]'
stream = tinyasr.Stream(native, 1)
stream.words = ["first"]
assert stream.update() == "first last"
native.finish.return_value = b'[{"type":"replace","words":[{"text":"revised"}]}]'
assert stream.update() == "revised"


class FakeModel:
    @contextlib.contextmanager
    def session(self, language):
        yield self

    def update(self, pcm=None):
        if pcm is None:
            return "final text"
        received.append(pcm)
        return "draft" if len(received) == 1 else "revision"

    def close(self):
        pass


received = []
drafts = []
engine = tinyasr.Engine(Path("."), "ru")
engine.model = FakeModel()
worker = tinyasr.Recognition(engine, drafts.append)
worker.start()
pcm = bytes(2560) + b"\x01\x02"
tmp = Path(tempfile.mkdtemp())
path = tmp / "rec.wav"
chain = Mock(stdout=io.BytesIO(pcm))
with patch.object(audio._ns, "open_stream", return_value=chain):
    recorder = audio.start_recording(path, worker)
    recorder.wait(2)
assert recorder.error  # EOF before stop is a disconnect
with wave.open(str(path)) as wav:
    assert wav.readframes(2000) == pcm
assert worker.finish() == "final text"
assert received == [pcm[:-2], pcm[-2:]]
assert drafts == ["draft", "revision"]

for overflow in (True, False):
    worker = tinyasr.Recognition(engine, drafts.append)
    if overflow:
        for i in range(65):
            worker.feed(b"xx")
    else:
        worker.cancel()
    worker.start()
    try:
        worker.finish()
    except RuntimeError as exc:
        assert ("fell behind" if overflow else "cancelled") in str(exc)
    else:
        raise AssertionError("invalid session produced a final")
assert len(drafts) == 2

# The final marker must not count as another audio frame at capacity.
worker = tinyasr.Recognition(engine, drafts.append)
for i in range(64):
    worker.feed(b"xx")
with engine.lock:
    worker.start()
    worker.end_input()
    worker.end_input()
assert worker.finish() == "final text"
assert received[2:] == [b"xx"] * 64

d = daemon._Daemon()
proc = Mock(error=None)
proc.poll.return_value = 0
worker = Mock()
worker.finish.return_value = "final text"
d._session = daemon._Recording("key", "hold", "rightalt", False, time.monotonic()-5,
                              proc, tmp, tempfile.TemporaryFile(), "fixture", None, False, worker)
with (patch.object(daemon, "KEEP_AUDIO_DIR", None), patch.object(daemon, "_notify"),
      patch.object(daemon, "transcribe_text") as whisper, patch.object(daemon, "send_keys") as send,
      patch.object(daemon, "copy_transcript", return_value=("final text", "10 chars")) as copy):
    d._finish_record(generation=d.view.generation + 1)
    worker.finish.assert_not_called()
    d._finish_record()
    d._finish_record()
    from queue_helpers import complete
    assert complete(d) == "copied"
    d.shutdown()
    worker.finish.assert_called_once()
    copy.assert_called_once_with("final text", cancel=d._stop_event)
    whisper.assert_not_called()
    send.assert_not_called()

# Overflow invalidates the transcript but the recorder's WAV survives for retry.
d = daemon._Daemon()
tmp = Path(tempfile.mkdtemp())
path = tmp / "rec.wav"
with wave.open(str(path), "wb") as wav:
    wav.setparams((1, 2, 16000, 0, "NONE", ""))
    wav.writeframes(pcm)
worker = tinyasr.Recognition(engine, drafts.append)
with engine.lock:
    worker.start()
    for _ in range(65):
        worker.feed(b"xx")
d._session = daemon._Recording("key", "hold", "rightalt", False, time.monotonic()-5,
                              proc, tmp, tempfile.TemporaryFile(), "overflow", None, False, worker)
original = path.read_bytes()
recovery = Path(tempfile.mkdtemp())
with (patch.object(daemon, "KEEP_AUDIO_DIR", None), patch.object(daemon, "_notify"),
      patch.object(failed, "FAILED_DIR", recovery),
      patch.object(daemon, "copy_transcript") as copy, patch.object(daemon, "send_keys") as send):
    d._finish_record()
    assert complete(d) == "error"
    d.shutdown()
    saved, = failed.list_failed()
    assert saved.read_bytes() == original
    copy.assert_not_called()
    send.assert_not_called()
