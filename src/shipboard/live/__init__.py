"""Foreground playback transcription to the clipboard, a window or a Herdr pane."""

from __future__ import annotations

import argparse
import fcntl
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import nullcontext
from functools import partial

from ..actions import copy_to_clipboard, send_keys
from ..config import DRY_RUN, LIVE_ENGINE, LIVE_LANGUAGE, LOCK_PATH, PASTE_COMBO
from ..locks import open_lock
from . import model, playback


def check_paste_combo() -> None:
    if "enter" in PASTE_COMBO.lower().split("+"):
        raise RuntimeError("live paste requires a paste_combo without Enter")


def _paste(phrase: str) -> None:
    copy_to_clipboard(phrase)
    send_keys(enter=False)


def _herdr(pane: str, phrase: str | None = None) -> None:
    # Check the target before loading the model. Never retry a write on timeout:
    # the pane may already have received the text.
    command = (["herdr", "pane", "get", pane] if phrase is None else
               ["herdr", "pane", "send-text", pane, "--", phrase])
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=5, start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        # TimeoutExpired includes the full command (and transcript) in its message.
        raise RuntimeError(f"Herdr timed out on pane {pane}, check the pane before retrying") from None
    if result.returncode:
        raise RuntimeError(f"Herdr could not reach pane {pane}, check 'herdr pane list'")


class Transcript:
    def __init__(self, copy: bool, deliver: Callable[[str], None] | None = None, *,
                 display: bool = True):
        self.display = display
        self.copy = copy
        self.deliver = deliver
        self.completed = ""
        self.last_copy = ""
        self.next_copy = 0.0
        self.preview = ""

    def update(self, text: str, final: bool) -> None:
        # Literal terminal input must never contain a line break or a control key.
        if not text.isprintable():
            text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
        preview = "" if final else text
        if self.display and sys.stdout.isatty() and self.preview != preview:
            width = max(1, shutil.get_terminal_size().columns - 2)
            self.preview = preview
            print("\r\033[K" + self.preview[-width:], end="", flush=True)
        if final and text:
            if self.display:
                print(text, flush=True)
            if self.deliver and not DRY_RUN and text.strip():
                self.deliver(text.strip() + " ")
        if not self.copy:
            return

        # A partial replaces the current phrase. Only completed phrases append.
        now = time.monotonic()
        if not final and (not text or now < self.next_copy):
            return
        current = " ".join(filter(None, (self.completed, text)))
        if final:
            self.completed = current
        if current and current != self.last_copy:
            copy_to_clipboard(current)
            self.last_copy = current
            self.next_copy = now + 0.5


def live_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="shipboard live",
        description="Transcribe PipeWire playback locally until Ctrl+C. "
                    "Show live text in the terminal and copy the growing transcript by default.",
    )
    parser.add_argument("--list-sinks", action="store_true", help="list playback outputs and exit")
    parser.add_argument("--sink", help="output name from --list-sinks (default: current output)")
    parser.add_argument("--language", default=LIVE_LANGUAGE, help="override playback language")
    parser.add_argument("--engine", choices=("nemotron", "tinyasr"), default=LIVE_ENGINE)
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument("--no-copy", action="store_true", help="terminal output only")
    destination.add_argument("--paste", action="store_true",
                             help="paste each completed phrase into the focused window without Enter")
    destination.add_argument("--herdr", metavar="PANE_ID",
                             help="append completed phrases directly to a Herdr pane without Enter")
    parser.add_argument("--download", action="store_true", help="cache Nemotron and exit")
    args = parser.parse_args(argv)
    try:
        if args.download:
            print(model.model_dir())
            return 0
        outputs, default = playback.sinks()
        if args.list_sinks:
            for name in outputs:
                print("*" if name == default else " ", name)
            return 0
        name = args.sink if args.sink is not None else default
        if name not in outputs:
            raise RuntimeError(f"no playback sink {name!r}, select an output with --list-sinks")

        deliver = None
        if args.herdr is not None:
            if not args.herdr.strip() or args.herdr.startswith("-"):
                parser.error("--herdr requires a pane ID from 'herdr pane list'")
            _herdr(args.herdr)
            deliver = partial(_herdr, args.herdr)
        elif args.paste:
            check_paste_combo()
            deliver = _paste

        recognizer = model.load_recognizer() if args.engine == "nemotron" else None
        transcript = Transcript(copy=not args.no_copy and deliver is None, deliver=deliver)
        with open_lock(LOCK_PATH) if transcript.copy or args.paste else nullcontext() as lock:
            if lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("Shipboard busy, try --no-copy or wait until idle") from None
            print(f"Listening to playback on {name} (Ctrl+C to finish)", file=sys.stderr)
            if deliver:
                target = f"Herdr pane {args.herdr}" if args.herdr else f"focused window ({PASTE_COMBO})"
                if DRY_RUN:
                    print(f"Dry run, input disabled for {target}", file=sys.stderr)
                else:
                    print(f"Appending completed phrases to {target} without Enter", file=sys.stderr)
            playback.capture(outputs[name], lambda audio: model.stream_audio(
                audio, args.language, transcript.update, args.engine, recognizer,
            ))
        return 0
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"shipboard live: {exc}", file=sys.stderr)
        return 1
