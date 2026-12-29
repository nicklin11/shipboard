"""Install the pinned multilingual streaming model and run it locally."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen

MODEL = "sherpa-onnx-nemotron-3.5-asr-streaming-0.6b-160ms-int8-2026-06-11"
URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{MODEL}.tar.bz2"
SHA256 = "a81909a1780d84cff16d73c15e13e67d9d81d8839faf14870d507d8499f7a61a"
FILES = ("tokens.txt", "encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx")
RATE = 16000


def model_dir() -> Path:
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    dest = base / "shipboard" / "models" / MODEL
    if all((dest / name).is_file() for name in FILES):
        return dest

    print("Downloading Shipboard live model (475 MB)…", file=sys.stderr)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        archive = Path(tmp) / "model.tar.bz2"
        with urlopen(URL, timeout=60) as response, archive.open("wb") as out:
            shutil.copyfileobj(response, out)
        with archive.open("rb") as src:
            if hashlib.file_digest(src, "sha256").hexdigest() != SHA256:
                raise RuntimeError("live model checksum mismatch, retry the download")

        print("Unpacking live model…", file=sys.stderr)
        required = {f"{MODEL}/{name}" for name in FILES}
        with tarfile.open(archive, "r|bz2") as tar:
            for member in tar:
                if member.isfile() and member.name in required:
                    name = Path(member.name).name
                    with tar.extractfile(member) as src, (Path(tmp) / name).open("wb") as out:
                        shutil.copyfileobj(src, out)
        dest.mkdir(exist_ok=True)
        for name in FILES:
            (Path(tmp) / name).replace(dest / name)
    return dest


def load_recognizer():
    try:
        import numpy  # noqa: F401
        import sherpa_onnx
    except ImportError as exc:
        raise RuntimeError(
            "install the live extra (pipx install --force '.[live]' in the checkout)"
        ) from exc
    path = model_dir()
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(path / "tokens.txt"),
        encoder=str(path / "encoder.int8.onnx"),
        decoder=str(path / "decoder.int8.onnx"),
        joiner=str(path / "joiner.int8.onnx"),
        num_threads=2,
        provider=f"cpu:{Path(__file__).parents[1] / 'ort-nospin.config'}",
        enable_endpoint_detection=True,
        rule2_min_trailing_silence=1.6,
    )


def transcribe(audio, recognizer, language, update):
    """Feed mono float PCM continuously. Flush the last words even on a short stop."""
    import numpy as np

    stream = recognizer.create_stream()
    stream.set_option("language", language)
    stream.set_option("keep_encoder_states", "1")

    def decode():
        while recognizer.is_ready(stream):
            recognizer.decode_stream(stream)
            final = recognizer.is_endpoint(stream)
            update(recognizer.get_result(stream), final)
            if final:
                recognizer.reset(stream)

    while data := audio.read(RATE // 25 * 4):
        stream.accept_waveform(RATE, np.frombuffer(data, dtype=np.float32))
        decode()
    # Pad the model's lookahead so a stop mid-phrase doesn't lose the tail.
    stream.accept_waveform(RATE, np.zeros(RATE, dtype=np.float32))
    stream.input_finished()
    decode()
    update(recognizer.get_result(stream), True)


def stream_audio(audio, language, update, engine, recognizer=None):
    if engine == "nemotron":
        return transcribe(audio, recognizer or load_recognizer(), language, update)
    if engine != "tinyasr":
        raise RuntimeError("live_engine must be tinyasr or nemotron")
    from ..config import TINYASR_DIR, TINYASR_LANG
    from ..tinyasr import Model

    if not TINYASR_DIR:
        raise RuntimeError("Set tinyasr_dir before using TinyASR playback")
    if language == "auto":
        language = TINYASR_LANG
    if language not in ("en", "ru", "uk"):
        raise RuntimeError("TinyASR supports en, ru and uk")
    recognizer = Model(Path(TINYASR_DIR).expanduser())
    try:
        with recognizer.session(language) as stream:
            # TinyASR returns cumulative text. Retire committed words so
            # long playback sessions neither repeat nor accumulate history.
            while data := audio.read(RATE * 80 // 1000 * 4):
                draft = stream.update(data, floating=True)
                if stream.words:
                    phrase = " ".join(stream.words)
                    update(phrase, True)
                    stream.words.clear()
                    if draft:
                        draft = draft.removeprefix(phrase).lstrip()
                if draft:
                    update(draft, False)
            update(stream.update(), True)
    finally:
        recognizer.close()
