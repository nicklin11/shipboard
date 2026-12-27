"""Wake word listener (sherpa-onnx KWS, streaming via pw-cat)."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib import request as urllib_request

from .actions import _notify
from .config import (CHANNELS, KWS_THREADS, MAX_HOLD, RATE, RECORD_TARGET,
                     SCROLL_SEND_ENTER, WAKEWORD_ACTION, WAKEWORD_COOLDOWN,
                     WAKEWORD_DEBUG, WAKEWORD_GRACE, WAKEWORD_KEYWORDS,
                     WAKEWORD_SHERPA_SCORE, WAKEWORD_SHERPA_THRESHOLD,
                     WAKEWORD_SILENCE_LEVEL, WAKEWORD_STOP_SILENCE)
from .logstate import _log, _write_state
from .silence import SilenceTimer

_WAKE_MODELS_DIR = Path.home() / ".local/share/shipboard/models"
_WAKE_VENV = Path.home() / ".local/share/shipboard-venv"
_WAKE_SILENCE_RMS = WAKEWORD_SILENCE_LEVEL / 32768.0
_SHERPA_MODEL_DIR = _WAKE_MODELS_DIR / \
    "sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20"
_SHERPA_KEYWORDS_FILE = _WAKE_MODELS_DIR / "sherpa-kws-keywords.txt"
_SHERPA_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/"
               "kws-models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20"
               ".tar.bz2")


def _parse_keywords(spec: str) -> list[tuple[str, str]]:
    """'alter capture:record, alter send:record_send' -> [(phrase, action)]."""
    out: list[tuple[str, str]] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            phrase, action = part.rsplit(":", 1)
            out.append((phrase.strip(), action.strip()))
        else:
            out.append((part, WAKEWORD_ACTION))
    return out


def _ensure_sherpa_model() -> bool:
    needed = ["tokens.txt", "en.phone",
              "encoder-epoch-13-avg-2-chunk-16-left-64.int8.onnx",
              "decoder-epoch-13-avg-2-chunk-16-left-64.onnx",
              "joiner-epoch-13-avg-2-chunk-16-left-64.int8.onnx"]
    if all((_SHERPA_MODEL_DIR / f).is_file() for f in needed):
        return True
    _WAKE_MODELS_DIR.mkdir(parents=True, exist_ok=True)
    _log("wakeword: downloading sherpa-onnx KWS model (~17MB) ...")
    import tarfile
    try:
        tmp = _WAKE_MODELS_DIR / "sherpa-kws.tar.bz2.tmp"
        urllib_request.urlretrieve(_SHERPA_URL, tmp)
        with tarfile.open(tmp, "r:bz2") as tf:
            if hasattr(tarfile, "data_filter"):  # 3.11.4+ / 3.12+
                tf.extractall(_WAKE_MODELS_DIR, filter="data")
            else:
                raise RuntimeError("tarfile safe-extract filter unavailable; "
                                   "upgrade Python to >=3.11.4")
        tmp.unlink(missing_ok=True)
        return all((_SHERPA_MODEL_DIR / f).is_file() for f in needed)
    except Exception as exc:
        _log(f"wakeword: sherpa model download failed: {exc}")
        return False


def _ensure_sherpa_keywords() -> bool:
    """Tokenize the configured phrases into the KWS keywords file.

    The generated file is cached across restarts, but regenerated whenever
    the configured phrases change (so editing wake words takes effect).
    text2token runs PER PHRASE: its multi-line mode misaligns lines when a
    phrase is missing from the en.phone lexicon, so one bad word must not
    corrupt the whole file — it is skipped and logged instead.
    """
    tokens = _SHERPA_MODEL_DIR / "tokens.txt"
    lexicon = _SHERPA_MODEL_DIR / "en.phone"
    raw = _WAKE_MODELS_DIR / "sherpa-kws-raw.txt"
    # zh-en model: phone+ppinyin keywords; the original phrase goes after
    # '@' with spaces replaced by underscores (the spotter reports that
    # form), so 'alter send' comes back as 'ALTER_SEND'.
    lines = [f"{phrase.upper()} @{phrase.upper().replace(' ', '_')}"
             for phrase, _ in _parse_keywords(WAKEWORD_KEYWORDS)]
    raw_text = "\n".join(lines) + "\n"
    if (_SHERPA_KEYWORDS_FILE.is_file() and raw.is_file()
            and raw.read_text() == raw_text):
        return True
    from sherpa_onnx import text2token

    outputs: list[str] = []
    for line in lines:
        phrase, label = line.rsplit(" ", 1)
        encoded = text2token([phrase], tokens=str(tokens),
                             tokens_type="phone+ppinyin", lexicon=str(lexicon))
        if not encoded or not encoded[0]:
            _log(f"wakeword: keyword {line!r} not tokenized — skipped")
            continue
        outputs.append(" ".join([*encoded[0], label]))
    if not outputs:
        _log("wakeword: no keywords tokenized — listener off")
        return False
    raw.unlink(missing_ok=True)
    _SHERPA_KEYWORDS_FILE.write_text("\n".join(outputs) + "\n")
    raw.write_text(raw_text)
    return True


class _SherpaKws:
    """sherpa-onnx open-vocabulary keyword spotter (phrase -> action)."""

    def __init__(self) -> None:
        import sherpa_onnx
        self.pairs = _parse_keywords(WAKEWORD_KEYWORDS)
        self.actions = {phrase.casefold(): action
                        for phrase, action in self.pairs}
        # provider string "cpu:<config>" lets sherpa forward onnxruntime
        # session config entries (e.g. allow_spinning=0 -> no idle CPU burn).
        _ort_cfg = Path(__file__).resolve().parent / "ort-nospin.config"
        _provider = f"cpu:{_ort_cfg}" if _ort_cfg.is_file() else "cpu"
        self.spotter = sherpa_onnx.KeywordSpotter(
            tokens=str(_SHERPA_MODEL_DIR / "tokens.txt"),
            encoder=str(_SHERPA_MODEL_DIR /
                        "encoder-epoch-13-avg-2-chunk-16-left-64.int8.onnx"),
            decoder=str(_SHERPA_MODEL_DIR /
                        "decoder-epoch-13-avg-2-chunk-16-left-64.onnx"),
            joiner=str(_SHERPA_MODEL_DIR /
                       "joiner-epoch-13-avg-2-chunk-16-left-64.int8.onnx"),
            keywords_file=str(_SHERPA_KEYWORDS_FILE),
            num_threads=KWS_THREADS, provider=_provider,
            keywords_score=WAKEWORD_SHERPA_SCORE,
            keywords_threshold=WAKEWORD_SHERPA_THRESHOLD,
        )
        self.stream = self.spotter.create_stream()

    def feed(self, audio) -> str | None:
        """Returns the detected phrase (or None)."""
        self.stream.accept_waveform(16000, audio)
        while self.spotter.is_ready(self.stream):
            self.spotter.decode_stream(self.stream)
        result = self.spotter.get_result(self.stream)
        if result:
            self.spotter.reset_stream(self.stream)
            # zh-en model reports the '@' original: underscores instead of
            # spaces ("ALTER_SEND") — normalize back to the phrase form.
            return result.strip().replace("_", " ")
        # NOTE: no reset_stream() here! is_ready()==False just means all
        # frames were consumed; resetting would wipe the decoder's keyword
        # hypotheses every chunk (80 ms) so a phrase spanning ~1s could
        # never accumulate enough score to trigger.
        return None

    def action_for(self, phrase: str) -> str:
        return self.actions.get(phrase.casefold(), WAKEWORD_ACTION)

    def describe(self) -> str:
        return "sherpa: " + ", ".join(p for p, _ in self.pairs)


def _wake_listen(self, stop_event: threading.Event) -> None:
    """Continuous listener: pw-cat -> detector -> record until silence."""
    _write_state(listener="starting")
    try:
        reason = _listen(self, stop_event)
    except Exception:
        reason = "listener crashed, check wake installation"
    if stop_event.is_set():
        _write_state(listener="stopped")
    else:
        _write_state(listener="failed", reason=reason)
        _log(f"wakeword: {reason}")


def _listen(self, stop_event):
    # onnxruntime's intra-op threads busy-spin when idle (3 sessions =
    # encoder/decoder/joiner = ~3 cores of pure spin). Make them sleep.
    os.environ.setdefault("ORT_DISABLE_SPIN_WAIT", "1")
    # Prefer the installed wake extra. Keep legacy environments as a fallback.
    try:
        for sp in (_WAKE_VENV / "lib").glob("python*/site-packages"):
            sys.path.append(str(sp))
        import numpy as np
        import sherpa_onnx  # noqa: F401 - check before downloading the model
        if not _ensure_sherpa_model() or not _ensure_sherpa_keywords():
            return "check wake model and keyword cache"
        detector = _SherpaKws()
    except ImportError:
        return "install shipboard[wake] and restart"
    except Exception:
        return "engine initialization failed, check wake model"

    cmd = ["pw-cat", "--record", "--rate", str(RATE), "--channels",
           str(CHANNELS), "--format", "s16", "--raw", "-"]
    if RECORD_TARGET:
        cmd += ["--target", RECORD_TARGET]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
    except OSError:
        return "cannot start pw-cat, check PipeWire tools"
    import atexit
    atexit.register(proc.terminate)

    last_trigger = 0.0
    timer = None
    announced = False
    next_level_log = 0.0
    try:
        while not stop_event.is_set():
            raw = proc.stdout.read(int(RATE * CHANNELS * 2 * 0.08))  # 80 ms
            if not raw:
                return "audio stream ended, check PipeWire source"
            audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            now = time.monotonic()
            rms = float(np.sqrt(np.mean(audio ** 2)))

            if not announced:
                _log(f"wakeword: listening ({detector.describe()})")
                _notify("shipboard", f"Wake word on: {detector.describe()}")
                announced = True

            if WAKEWORD_DEBUG and now >= next_level_log:
                next_level_log = now + 1.0
                bar = "▁▂▃▄▅▆▇█"[min(7, int(rms * 40))]
                _log(f"wakeword: lvl {rms:.3f} {bar}")

            # While a wake-triggered recording is running: stop on silence
            # or the max-record cap. Silence is ignored during the post-
            # trigger grace period (user needs a beat to start dictating).
            if self.recording and self.wake_rec:
                gen = self._rec_gen
                if timer is None or timer.start != self.rec_t0:
                    timer = SilenceTimer(self.rec_t0, WAKEWORD_GRACE,
                                         WAKEWORD_STOP_SILENCE, _WAKE_SILENCE_RMS)
                stop, meter = timer.feed(now, rms)
                _write_state(listener="listening", read=now, meter=meter, gen=gen)
                if stop or now - timer.start > MAX_HOLD:
                    reason = "silence" if stop else "max record"
                    _log(f"wakeword: {reason} — finishing recording")
                    self._finish_record(from_wake=True, generation=gen)
                continue

            _write_state(listener="listening", read=now)
            if self.recording or now - last_trigger < WAKEWORD_COOLDOWN:
                continue
            phrase = detector.feed(audio)
            if phrase:
                last_trigger = now
                action = detector.action_for(phrase)
                _log(f"wakeword: DETECTED {phrase!r} -> {action}")
                if action == "paste":
                    _notify("shipboard", f"Paste (wake word: {phrase})")
                    self._inject_q.put(SCROLL_SEND_ENTER)
                    continue
                _notify("shipboard", f"Wake word detected: {phrase}")
                self.wake_rec = True
                self._start_record()
                if not self.recording:
                    self.wake_rec = False  # start failed/lock busy: nothing to control
                # autosend is set AFTER _start_record: the latter resets
                # autosend=False at the start of every recording, so setting
                # it before was silently wiped (wake record_send never sent).
                # Same order as the key path (_on_pause/_on_scrolllock).
                self.autosend = action == "record_send" and self.recording
                _log(f"wakeword: trigger autosend={self.autosend} wake_rec={self.wake_rec}")
                timer = None
    except (OSError, ValueError):
        return "audio read failed, check PipeWire source"
    finally:
        try:
            proc.terminate()
        except Exception:
            pass
    _log("wakeword: listener stopped")
