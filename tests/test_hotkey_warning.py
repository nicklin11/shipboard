import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from unittest.mock import Mock

from shipboard import cli, config, daemon


def test_detached_warning(monkeypatch, capsys):
    monkeypatch.setattr(config, "KEY_BINDINGS", [{"key": "rightalt"}])
    monkeypatch.setattr(cli, "_daemon_pids", lambda: [])
    monkeypatch.setattr(cli, "_spawn_daemon", Mock())
    monkeypatch.setattr(cli, "_restart_daemon", Mock(return_value="restarted"))
    monkeypatch.setattr(cli, "_watch_devices", lambda: [])
    monkeypatch.setattr(daemon, "_input_access_issue", lambda: "try this\nsudo example")
    for run in (cli._start_daemon, cli._restart_main):
        assert run() == 0
        assert capsys.readouterr().err == f"shipboard: {daemon._hotkey_warning()}\n"
    device = Mock()
    monkeypatch.setattr(cli, "_watch_devices", lambda: [device])
    cli._report_hotkeys()
    device.close.assert_called_once()
    assert not capsys.readouterr().err


def test_unreadable_relay(monkeypatch):
    import glob
    monkeypatch.setattr(glob, "glob", lambda _: ["/dev/input/event258"])
    monkeypatch.setattr(daemon.Path, "read_text", lambda _: "shipboard-keys\n")
    monkeypatch.setattr(daemon.os, "access", lambda *_: False)
    assert daemon._hotkey_warning().endswith("\nsudo systemctl restart shipboard-key-relay")
