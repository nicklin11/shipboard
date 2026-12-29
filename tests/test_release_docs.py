from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")


def test_quick_start_uses_reviewed_artifact_not_unverified_index():
    # Issue #82: PyPI name is not a verified release artifact.
    assert "pipx install shipboard          # or: pip install shipboard" not in README
    assert "git archive" in README
    assert "pipx install ./" in README or "pipx install ./shipboard" in README
    assert "contrib/key-relay" in README
    assert "contrib/tinyasr" in README


def test_quick_start_documents_prerequisites_and_local_bind():
    for needle in [
        "Python >= 3.11",
        "evdev",
        "build",  # build prerequisites for evdev source build
        "pipx ensurepath",
        "PipeWire",
        "wl-clipboard",
        "systemd --user",
        "/dev/dri/renderD128",
        "cold model download",
        "backend up --host 127.0.0.1",
    ]:
        assert needle in README, needle
    # Remote use is an explicit exception to the local-only privacy claim.
    assert "remote" in README.lower()
    assert "privacy" in README.lower()


def test_readme_documents_upgrade_path():
    lower = README.lower()
    for needle in [
        "## upgrade",
        "back up",
        "shipboard.toml",
        "stop the old version",
        "lock paths",
        "10300",
        "10301",
        "refresh rendered units",
        "doctor",
        "status -v",
        "copy-only",
        "rollback",
        "v0.1.0",
    ]:
        assert needle.lower() in lower, needle
