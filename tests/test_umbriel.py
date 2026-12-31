import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import realtime


def test_umbriel_ime():
    window = dict(id="abc", pid=42, focused=True, xwayland=False)
    env = dict(UMBRIEL_SOCKET="/test", SHIPBOARD_REALTIME_IME="1")
    with (patch.dict(os.environ, env, clear=True),
          patch.object(realtime, "DRY_RUN", False),
          patch.object(subprocess, "check_output", return_value=json.dumps(window)) as query,
          patch.object(realtime.ime, "connect") as connect,
          patch.object(realtime, "Editor") as editor):
        output = realtime.Output()
        assert output.target == (("abc", 42), None)
        assert query.call_args.args[0] == ["umbriel", "focused-window", "--json"]
        assert output.render("draft")
        query.return_value = json.dumps(dict(window, id="other"))
        assert not output.render("final", final=True)
        connect.return_value.update.assert_called_once()
        output.close()
        query.return_value = json.dumps(window)
        realtime.Output(allow_ime=False).close()
        connect.assert_called_once()
        connect.return_value = None
        realtime.Output().close()
        editor.assert_not_called()
        for bad in (None, {}, dict(window, focused=False), dict(window, pid=0),
                    dict(window, xwayland=True), dict(window, id="")):
            query.return_value = json.dumps(bad)
            assert realtime.focus() is None
        query.side_effect = subprocess.TimeoutExpired("umbriel", 0.4)
        assert realtime.focus() is None
        os.environ["NIRI_SOCKET"] = "/nested"
        query.reset_mock()
        assert realtime.focus() is None
        query.assert_not_called()
