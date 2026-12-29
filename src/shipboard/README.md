# Shipboard internals

See the [project README](../../README.md) for installation, configuration, and CLI usage. This page describes the package structure rather than duplicating the user guide.

## Architecture

| Module | Responsibility |
|---|---|
| `daemon.py` | Input event loop, recording lifecycle, trigger dispatch and deferred key injection |
| `audio.py` | Audio capture and recorder lifecycle, including optional noise suppression |
| `stt.py` | Whisper HTTP requests, server wake-up, transcript parsing and the transcribe-and-copy helper |
| `actions.py` | Text normalization, clipboard, notifications and key injection wrappers |
| `platform_adapters.py` | Platform-specific capture, clipboard, notification and injection implementations |
| `config.py` | Configuration loading, validation and key bindings |
| `wake.py`, `vad.py`, `ns.py`, `silence.py` | Wake-word detection, endpoint detection and audio filtering |
| `live/` | Streaming playback transcription and delivery |
| `locks.py`, `failed.py`, `logstate.py` | Lock files, failed recording retention and runtime state/logging |
| `backend.py` | Whisper container and service management |
| `cli.py`, `setup_tui.py`, `doctor.py` | Commands, interactive configuration and diagnostics |

## Trigger and delivery modes

Configure `[[key_bind]]` tables in `~/.config/shipboard/shipboard.toml` (or use `shipboard setup`). Each key supports tap, hold and toggle actions; toggle overrides tap. For example:

```toml
[[key_bind]]
key = "rightalt"
tap = "paste"
hold = "record"
hold_threshold = 0.25
```

`record` transcribes to the clipboard; `record_send` also injects the paste shortcut and optionally Enter; `paste` injects the shortcut for the current clipboard. `live`, `live_paste` and `playback` capture playback output. See the project README for their distinct behavior and wake-word configuration.

Automatic paste targets the focused window at delivery time, not necessarily the window focused when recording began. The `send_enter`, `scroll_send_enter` and `both_send_enter` settings control submission. Modifier-key triggers can also fire during ordinary shortcuts.

## Recording lifecycle

The daemon tracks an active `_Recording` session, including its recorder, temporary directory and lock. `_claim_record` and the recording generation guard coordinate competing stop events. Whisper transcription and clipboard delivery are currently coupled through `_transcribe_copy`; deferred key injection uses `_inject_q`. Failed STT recordings can be retained for `shipboard retry`.

The Linux daemon uses evdev and the recording path normally uses PipeWire. Platform adapters provide additional implementations for individual operations; this does not imply full daemon support on every platform.

Configuration precedence is built-in defaults, TOML, then environment overrides where supported. See `config.py` and the project README for current options. The tests under `tests/` cover recording lifecycle, trigger timing, STT, platform adapters, audio filters and recovery.
