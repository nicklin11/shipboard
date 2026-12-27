# Stabilizing Shipboard

Pick one reproducible failure from [the roadmap](https://github.com/nicklin11/shipboard/issues/57).
Check current main and related work. Trace the trigger in `daemon.py` or
`wake.py` through capture in `audio.py`, transcription in `stt.py` and
clipboard or key delivery in `actions.py`. Live playback has its own session.

Use Python 3.11+ with pytest and evdev as in [CI](.github/workflows/ci.yml).
Run `python -m pytest -q`. The [test runner](tests/test_suite.py) executes
each script in an isolated home. Add a failing synthetic example first,
then make one behavioral change and rerun the focused test and full suite.
For example, use `python -m pytest -q -k 'listener_status or silence'`.
Keep file moves separate. Record important choices and alternatives near
the code or in the change description.

Keep defaults < TOML < environment, existing hotkeys, hold/tap/toggle
timing, independent Enter settings and at most one delivery. Check
[finish ownership](tests/test_processing_notify.py), [privacy](tests/test_transcript_privacy.py)
and [locks](tests/test_locks.py). Preserve retryable audio on STT failure.
Release children, locks and temporary files on every exit.

## Local smoke check

Compare `PYTHONPATH=src python -m shipboard status -v` with
`shipboard status -v`. The latter usually runs a separate installed copy.
Check `command -v shipboard`, `pipx list` and `pipx runpip shipboard show shipboard`.
Check the PID in the daemon lock against the running process and its launch
time. A version number alone cannot identify a checkout revision.

Wait for idle before stopping or restarting, which interrupts recordings.
For a local pipx build use `pipx install --force ".[live,wake]"` from the
checkout, keeping only the extras in use. Restart to load the new code.
For opt-in diagnostics run `shipboard restart --log`, then `shipboard logs -f`.
Try a copy-only recording with automatic sending disabled. Check progress
and one clipboard update. Run `shipboard restart` to end detached logging.
Keep logs private. Never post recordings, transcripts, config or local paths.

## Handoff

- Issue and commit or PR
- Behavior changed, design choice and alternatives considered
- Automated checks and results
- Manual checks and results, including any untested hardware
- Remaining uncertainty and next step
