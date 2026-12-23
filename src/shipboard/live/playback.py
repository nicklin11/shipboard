"""PipeWire monitor capture. Only audio sinks are eligible targets."""

from __future__ import annotations

import json
import signal
import subprocess

from .model import RATE


def sinks() -> tuple[dict[str, int], str | None]:
    graph = json.loads(subprocess.check_output(["pw-dump"], timeout=5))
    outputs = {}
    default = None
    for obj in graph:
        if obj["type"] == "PipeWire:Interface:Node":
            props = obj["info"]["props"]
            if props.get("media.class") == "Audio/Sink":
                outputs[props["node.name"]] = int(props["object.serial"])
        elif obj.get("props", {}).get("metadata.name") == "default":
            for entry in obj.get("metadata", []):
                if entry.get("subject") == 0 and entry.get("key") == "default.audio.sink":
                    default = (entry.get("value") or {}).get("name")
    return outputs, default


def record_wav(path):
    outputs, default = sinks()
    if default not in outputs:
        raise RuntimeError("No default PipeWire playback output")
    return start_recorder(outputs[default], path)


def start_recorder(serial: int, path=None):
    # Serial numbers don't get recycled like node IDs. Forbid rerouting if
    # headphones disappear between discovery and connection or during capture.
    command = [
        "pw-record", f"--rate={RATE}", "--channels=1",
        "--latency=40ms", f"--target={serial}",
        ("--properties={ stream.capture.sink=true node.dont-fallback=true "
         "node.dont-reconnect=true node.dont-move=true }"),
    ]
    if path is not None:
        return subprocess.Popen([*command, "--format=s16", str(path)], start_new_session=True)
    command.extend(["--raw", "--format=f32", "-"])
    return subprocess.Popen(command, stdout=subprocess.PIPE, start_new_session=True)


def capture(serial: int, consume):
    stopped = False

    def stop(signum, frame):
        nonlocal stopped
        stopped = True
        proc.terminate()

    with start_recorder(serial) as proc:
        # Interrupt the producer only. Drain queued samples and finish decoding
        # before returning, even if Ctrl+C arrived in the middle of a copy.
        previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            consume(proc.stdout)
            if not stopped:
                raise RuntimeError("playback capture ended unexpectedly, check --list-sinks")
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            if proc.poll() is None:
                proc.kill()
