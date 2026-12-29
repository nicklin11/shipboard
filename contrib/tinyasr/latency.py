"""Synthetic, paced replay into an isolated Qt editor. Never use desktop input."""
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication, QPlainTextEdit

from shipboard import realtime, tinyasr
from shipboard.latency import Trace


class Editor(QPlainTextEdit):
    copy_request = pyqtSignal(str)
    edit_request = pyqtSignal(str, str)

    def edit_and_render(self, old, new):
        before = self.viewport().grab().toImage()
        assert self.toPlainText() == "L" + old + "R"
        cursor = self.textCursor()
        cursor.setPosition(1)
        cursor.setPosition(self.document().characterCount() - 2, cursor.MoveMode.KeepAnchor)
        cursor.insertText(new)
        self.setTextCursor(cursor)
        assert self.toPlainText() == "L" + new + "R"
        if self.viewport().grab().toImage() != before:
            self.trace.mark("pixels", self.output.seq)


@patch.dict(os.environ, SHIPBOARD_REALTIME_IME="0")
def replay(engine, editor, pcm):
    trace = editor.trace
    out = editor.output = realtime.Output()
    out.timing = trace
    worker = tinyasr.Recognition(engine, lambda text: out.submit(text, worker.seq))
    worker.timing = trace
    worker.start()
    deadline = time.monotonic()
    for stage, data in [("speech", pcm), ("pause", bytes(96000)), ("resume", pcm)]:
        trace.mark(stage)
        for pos in range(0, len(data), 2560):
            frame = data[pos:pos+2560]
            worker.feed(frame)
            deadline += len(frame) / 32000
            time.sleep(max(0, deadline - time.monotonic()))
    trace.mark("release")
    if not out.finish(worker.finish(), False):
        raise RuntimeError("Offscreen final edit failed")
    trace.mark("complete")


if __name__ == "__main__":
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication([])
    if app.platformName() != "offscreen":
        raise RuntimeError("Requires offscreen Qt")
    editor = Editor()
    editor.show()
    blocking = Qt.ConnectionType.BlockingQueuedConnection
    editor.copy_request.connect(lambda text: app.clipboard().setText(text), blocking)
    editor.edit_request.connect(editor.edit_and_render, blocking)
    engine = tinyasr.Engine(Path(sys.argv[1]), "ru")
    pcm = subprocess.check_output(
        ["ffmpeg", "-loglevel", "error", "-i", sys.argv[3], "-ar", "16000",
         "-ac", "1", "-f", "s16le", "-"])
    with (ThreadPoolExecutor(1) as pool,
          patch.object(realtime, "focus", return_value=(1, 1)),
          patch.object(realtime, "copy_to_clipboard", editor.copy_request.emit),
          patch.object(realtime, "Editor") as factory):
        factory.return_value.replace.side_effect = editor.edit_request.emit
        for _ in range(int(sys.argv[2])):
            editor.setPlainText("LR")
            editor.trace = Trace(uuid4().hex)
            task = pool.submit(replay, engine, editor, pcm)
            while not task.done():
                app.processEvents()
                time.sleep(.001)
            task.result()
    engine.close()
