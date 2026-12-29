"""Exercise setup and reload in separate processes with no personal config."""
import os
from pathlib import Path
import subprocess
import sys
import tomllib

import pytest


@pytest.fixture
def profile(tmp_path):
    path = tmp_path / ".config" / "shipboard" / "shipboard.toml"
    path.parent.mkdir(parents=True)
    env = dict(HOME=str(tmp_path), XDG_CONFIG_HOME=str(path.parent.parent),
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
               PATH=os.environ["PATH"])

    def run(keys=None, **extra):
        args = ["-m", "shipboard", "setup", "--cli"] if keys else [
            "-c", "from shipboard.config import *; print(SEND_ENTER, "
            "SCROLL_SEND_ENTER, BOTH_SEND_ENTER, WAKEWORD_KEYWORDS, KEY_BINDINGS)"]
        return subprocess.run([sys.executable, *args], env={**env, **extra},
                              text=True, input=keys, check=True, capture_output=True,
                              timeout=10).stdout

    return path, run


LEGACY = 'send_enter = false\nwakeword_keywords = "alpha:record,beta:record"\n'


@pytest.mark.parametrize("source", [
    LEGACY,
    'send_enter = true\nscroll_send_enter = false\nboth_send_enter = true\n'
    'wakeword_record = "one | two"\nwakeword_realtime = "stream"\n',
    'wakeword_action = "paste"\nwakeword_keywords = "one,two,three:live"\n',
    Path(__file__).resolve().parents[1].joinpath("shipboard.toml.example").read_text(),
    "",
], ids=["legacy", "mixed", "implicit", "example", "empty"])
def test_no_edit(profile, source):
    path, run = profile
    path.write_text(source)
    before = run()
    run("s\nq\n")
    assert run() == before
    assert path.read_text() == source


@pytest.mark.parametrize("override", ["", "scroll_send_enter = false\n",
                                      "both_send_enter = true\n"])
def test_edit_global(profile, override):
    path, run = profile
    source = LEGACY + override + """
prompt = "Привет"
wakeword_stop_silence = 3.75
[[key_binding]]
key = "f13"
tap = "paste"
hold_threshold = 0.123456789
[custom]
"foo.bar" = [1, 2]
"""
    path.write_text(source)
    run("s\n4\n2\ny\ns\nq\ns\nq\n", SHIPBOARD_LOCK="/env",
        SHIPBOARD_WAKEWORD_KEYWORDS="env:paste", SHIPBOARD_SEND_ENTER="1")
    assert tomllib.loads(path.read_text()) == dict(tomllib.loads(source), send_enter=True)
    scroll = "scroll" not in override
    assert run().startswith(f"True {scroll} True alpha:record,beta:record ")


def test_explicit_same_value_stops_inheriting(profile):
    path, run = profile
    path.write_text(LEGACY)
    run("4\n3\nn\n2\ny\ns\nq\nq\n")
    assert run().startswith("True False True ")
    assert "both_send_enter" not in tomllib.loads(path.read_text())


def test_add_action_to_legacy(profile):
    path, run = profile
    path.write_text(LEGACY)
    run("3\n3\nship\ns\nq\nq\n", SHIPBOARD_WAKEWORD_KEYWORDS="env:paste")
    assert run().strip() == "False False False alpha:record, beta:record, ship:record_send []"


def test_unlisted_and_implicit_actions(profile):
    path, run = profile
    path.write_text('wakeword_action = "paste"\nwakeword_keywords = "a:live,b,c:record"\n')
    run("3\n2\nnew | more\ns\nq\nq\n", SHIPBOARD_WAKEWORD_ACTION="record")
    assert run().endswith("a:live, b, new:record, more:record []\n")
