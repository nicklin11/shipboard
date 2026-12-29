"""Local TinyASR C API. One model per worker, one session per utterance."""

import ctypes as c
import json
import os
import queue
import threading
from contextlib import contextmanager
from pathlib import Path


class Model:
    def __init__(self, root: Path, threads=1):
        lib = c.CDLL(str(root / "target/release/libtinyasr.so"))

        def bind(name, result, *args):
            fn = getattr(lib, "tinyasr_" + name)
            fn.restype = result
            fn.argtypes = args
            return fn

        ptr, string, size, uint = c.c_void_p, c.c_char_p, c.c_size_t, c.c_uint32
        load = bind("load_file", ptr, string, string, string, size)
        self.free = bind("free", None, ptr)
        self.new = bind("session_new", ptr, ptr, string, ptr, uint, c.c_int, string, size)
        self.push = bind("session_push", string, ptr, ptr, size)
        self.finish = bind("session_finish", string, ptr)
        self.release = bind("session_free", None, ptr)
        err = c.create_string_buffer(512)
        files = [os.fsencode(root / "models" / f) for f in ("en-ru-uk.tzf", "silero_vad.onnx")]
        self.handle = load(*files, err, len(err))
        if not self.handle:
            raise RuntimeError(err.value.decode())
        bind("set_threads", None, ptr, uint)(self.handle, threads)

    def close(self):
        if self.handle:
            self.free(self.handle)
            self.handle = None

    @contextmanager
    def session(self, language):
        err = c.create_string_buffer(512)
        session = self.new(self.handle, language.encode(), None, 4, 0, err, len(err))
        if not session:
            raise RuntimeError(err.value.decode())
        try:
            yield Stream(self, session)
        finally:
            self.release(session)


class Stream:
    def __init__(self, model, session):
        self.model = model
        self.session = session
        self.words = []
        self.timing = None
        self.seq = 0

    def update(self, pcm=None, *, floating=False):
        if pcm is None:
            if self.timing:
                self.timing.mark("finish", self.seq)
            data = self.model.finish(self.session)
        else:
            import numpy as np
            samples = np.frombuffer(pcm, dtype="<f4" if floating else "<i2")
            if not floating:
                samples = samples.astype(np.float32) * (1 / 32768)
            if self.timing:
                self.timing.mark("push", self.seq)
            data = self.model.push(self.session, samples.ctypes.data, samples.size)
        if self.timing:
            self.timing.mark("finished" if pcm is None else "pushed", self.seq)
        if not data:
            raise RuntimeError("TinyASR decode failed")
        # None means no text event. An empty list clears the mutable tail.
        draft = None
        for event in json.loads(data):
            if self.timing:
                kind = event["type"]
                self.timing.mark(kind if kind in ("partial", "replace", "commit") else "other", self.seq)
            if event["type"] == "partial":
                draft = event["open"] + event["tail"]
                if self.timing and not draft:
                    self.timing.mark("empty_partial", self.seq)
            elif event["type"] in ("commit", "replace"):
                if event["type"] == "replace":
                    self.words.clear()
                self.words.extend(w["text"] for w in event["words"])
                draft = []
        if pcm is None:
            return " ".join(self.words)
        if draft is not None:
            return " ".join(self.words + [w["text"] for w in draft])


class Engine:
    """Serialize access to a lazily loaded model across recording generations."""

    def __init__(self, root, language):
        self.root = root
        self.language = language
        self.lock = threading.Lock()
        self.model = None
        self.closed = threading.Event()

    def close(self):
        self.closed.set()
        # Never free an active native handle or hang daemon exit on a stuck call.
        if not self.lock.acquire(timeout=2):
            return
        try:
            if self.model:
                self.model.close()
                self.model = None
        finally:
            self.lock.release()


class Recognition(threading.Thread):
    """The recorder never waits for inference. Overflow invalidates the final."""

    MAX_FRAMES = 64

    def __init__(self, engine, preview):
        super().__init__(daemon=True, name="tinyasr")
        self.engine = engine
        self.preview = preview
        self.frames = queue.Queue(maxsize=self.MAX_FRAMES + 1)
        self.cancelled = threading.Event()
        self.error = None
        self.text = ""
        self.input_closed = False
        self.timing = None
        self.captured = self.seq = 0

    def feed(self, pcm):
        if not self.cancelled.is_set():
            try:
                if self.timing:
                    self.captured += 1
                    self.timing.mark("capture", self.captured)
                # One PCM producer. Only cancellation can add a marker
                # concurrently, and end_input runs after the recorder stops.
                if self.frames.qsize() >= self.MAX_FRAMES:
                    raise queue.Full
                self.frames.put_nowait(pcm)
            except queue.Full:
                if self.timing:
                    self.timing.mark("overflow", self.captured)
                self.error = "TinyASR fell behind capture"
                self.cancelled.set()

    def run(self):
        try:
            if self.timing:
                self.timing.mark("lock_wait")
            with self.engine.lock:
                if self.timing:
                    self.timing.mark("locked")
                if self.engine.closed.is_set():
                    self.cancelled.set()
                if self.cancelled.is_set():
                    return
                if self.engine.model is None:
                    self.engine.model = Model(self.engine.root)
                with self.engine.model.session(self.engine.language) as stream:
                    if self.timing:
                        stream.timing = self.timing
                    while not self.cancelled.is_set():
                        pcm = self.frames.get()
                        if self.cancelled.is_set():
                            break
                        if self.timing:
                            self.seq += 1
                            stream.seq = self.seq
                            self.timing.mark("eof" if pcm is None else "dequeue", self.seq)
                        if pcm is None:
                            self.text = stream.update()
                            break
                        draft = stream.update(pcm)
                        if self.timing:
                            self.timing.mark("emit" if draft is not None else "no_draft", self.seq)
                        if draft is not None and not self.cancelled.is_set():
                            self.preview(draft)
        except Exception as exc:
            self.error = f"TinyASR: {exc}"
            self.cancelled.set()

    def cancel(self):
        self.cancelled.set()
        try:
            self.frames.put_nowait(None)
        except queue.Full:
            pass

    def end_input(self):
        # The recorder owner calls this before FIFO handoff so a slow earlier
        # delivery cannot keep the model lock and starve the next capture.
        if self.input_closed:
            return
        self.input_closed = True
        # Reserve one slot beyond the PCM limit even while another
        # session holds the engine lock. Cancellation may already have
        # queued its own marker, in which case the consumer will exit.
        if not self.cancelled.is_set():
            try:
                self.frames.put_nowait(None)
            except queue.Full:
                if not self.cancelled.is_set():
                    raise

    def finish(self):
        self.end_input()
        self.join(timeout=10)
        if self.is_alive():
            self.cancel()
            raise RuntimeError("TinyASR finalization timed out")
        if self.error or self.cancelled.is_set():
            raise RuntimeError(self.error or "TinyASR cancelled")
        return self.text
