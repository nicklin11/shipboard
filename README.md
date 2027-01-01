# shipboard

On-demand local speech-to-text for Linux desktops, plus a voice input daemon
for agent TUIs.

A whisper.cpp server that **sleeps when idle** (frees ~1.5 GiB of VRAM) and
**wakes on the first request**, paired with `shipboard` — a compositor-agnostic
daemon that turns trigger keys (and optional wake words) into dictation:
record → whisper → clipboard → paste → Enter.

[TinyASR microphone streaming](contrib/tinyasr/README.md) is available for manual validation as the planned primary dictation path.

By default everything runs locally — no cloud, no audio leaves your machine.
If you explicitly configure a remote Whisper/proxy endpoint (for example a
Tailscale address), audio/transcripts go to that host over that network.

```
┌────────────┐  evdev   ┌──────────────┐  pw-record  ┌──────────────┐
│ trigger key│ ───────► │ shipboard   │ ──────────► │  audio.wav   │
│ / wake word│          │ (daemon)     │             └──────┬───────┘
└────────────┘          └──────┬───────┘                    ▼
                               │ wl-copy           ┌─────────────────┐
                               ▼                   │ whisper.cpp     │
                        ┌──────────────┐  HTTP     │ container       │
                        │  clipboard   │ ◄─────────┴────────┬────────┘
                        └──────┬───────┘   wakes on demand,
                               ▼           sleeps when idle
                        paste + Enter (send modes)
```

## Privacy

The default local setup keeps audio and transcripts on your machine: Shipboard
records locally, sends audio to your configured local Whisper endpoint, and
puts transcripts on the local clipboard. The `live` command also shows text in
the terminal. Notifications show a character count by default. Set
`show_transcript = true` (setup → STT / whisper) for a 100-character
notification preview. Runtime state and session traces omit transcript previews.

**Remote exception:** if you expose the wake proxy on a Tailscale/non-local
address (`backend up --host <tailnet-ip>` or an auto-detected tailnet IP),
audio is sent over that network to the host running Whisper and transcripts
return over the same path. The proxy has no app authentication, so use this
only on a trusted tailnet/private network and keep local-only `127.0.0.1`
for the default quick start.

## How the pieces fit

| Piece | What it is | Where it lives |
|---|---|---|
| **shipboard daemon** | evdev key listener + optional sherpa-onnx wake words + pw-record capture + whisper HTTP client | installed Python package (`src/shipboard/`) |
| **whisper.cpp container** | `whisper-local` via docker compose, Vulkan build, `large-v3-turbo` | packaged asset `assets/docker-compose.yml`, started by `shipboard backend up` |
| **wake proxy** | tiny HTTP proxy: wakes the container on the first request, then relays | packaged asset `assets/scripts/whisper_wake_proxy.py` + `whisper-tailnet-proxy.service` |
| **idle-stop** | systemd timer, checks every minute, `docker stop` after 5 min of silence | packaged asset `assets/scripts/whisper_idle_stop.sh` + `whisper-idle-stop.{service,timer}` |

The daemon only needs the proxy's URL — it never talks to docker itself,
except for the on-demand `docker start` when it wakes the container directly.

Every deploy asset ships **inside the wheel** (`shipboard/assets/`), so
nothing depends on a checkout: `shipboard backend up` renders the units with
absolute installed paths and points compose at the packaged file.

## Requirements

- Linux, **Python >= 3.11**, and `pipx` (or `pip`) on `PATH` (`pipx ensurepath`).
- Build prerequisites for `evdev` when no compatible wheel is available (for
  example on CPython 3.14 Linux x86_64): a C compiler and Python headers
  (`build-essential`/`gcc` + `python3-dev` on Debian/Ubuntu,
  `base-devel` + `python` on Arch). The source build works once those are installed.
- PipeWire tools (`pw-cat` / `pw-record`), `wl-clipboard`, and a `systemd --user`
  session for the daemon/proxy/idle-stop units.
- Trigger access and injection permissions: install the key relay
  (`sudo contrib/key-relay/install.sh --keys ...`, see
  [key relay](contrib/key-relay/README.md)) or, less safely, add the user to
  `input`. Injection uses the configured backend (uinput/wtype/pynput) and
  needs its normal desktop permissions.
- For the packaged Whisper backend: Docker Compose and a GPU supported by
  whisper.cpp's Vulkan build (AMD/Intel/NVIDIA). The compose file exposes
  `/dev/dri/renderD128`; the first start performs a cold model download into
  the Docker volume. Use `--no-config` / a separate config if you do not want
  local backend URLs written.

## Quick start

Use a reviewed checkout (commit or tag) or a wheel built from it. Do not assume
the `shipboard` name on a package index points to this release. You can export
a reviewed commit with `git archive` and build the wheel from that source.

```bash
# From a reviewed checkout (has contrib/key-relay and contrib/tinyasr):
git clone https://github.com/nicklin11/shipboard.git
cd shipboard
git checkout <reviewed-commit-or-tag>   # e.g. a reviewed release commit; keep existing tag v0.1.0 unchanged

python -m pip install --upgrade build
python -m build --wheel
pipx install ./dist/shipboard-*.whl     # or: pip install ./dist/shipboard-*.whl

# Local-only backend (no Tailscale exposure, no app authentication):
shipboard backend up --host 127.0.0.1

shipboard setup                 # keys / STT / wake words (TUI, or --cli)
systemctl --user enable --now shipboard
```

`backend up --host 127.0.0.1` keeps the wake proxy local. Without `--host`,
`backend up` prefers a Tailscale IP when available (see Remote use below); only
use that on a trusted tailnet because the proxy has no app authentication.

To obtain optional components from the same reviewed checkout:
- **Key relay** (preferred trigger permissions): `sudo contrib/key-relay/install.sh --keys rightalt`
  (see [key relay](contrib/key-relay/README.md)).
- **TinyASR** (optional real-time dictation): follow [contrib/tinyasr/README.md](contrib/tinyasr/README.md)
  and point `tinyasr_dir` at the built checkout.

For source development in that checkout, `pip install -e .` works with the same commands.

`backend up` is idempotent: it creates the external volume if missing, starts
the container, waits on the healthcheck, installs the proxy/idle-stop units and
the `shipboard.service` user unit (enables proxy + idle-stop timer, restarts
the proxy; the daemon unit is installed but not enabled), and writes
`whisper_url` / `whisper_health_url` into
`~/.config/shipboard/shipboard.toml` (add `--no-config` to skip that).
Working from a checkout instead? `pip install -e .` and the same commands apply.

```bash
shipboard backend stop          # release VRAM, keep daemon and wake proxy running
shipboard unload                # alias for backend stop
shipboard backend status        # container / model / proxy / URL, one exit code
shipboard backend status --json # same, for scripts (glimpse doctor and friends)
```

Stopping Whisper can interrupt an active transcription. The next request wakes
it again on setups with on-demand wake enabled. Both commands require Docker
access or the optional system unit `whisper-guard-unload.service` for
`whisper-local`. Stopping an already stopped container succeeds.

## Upgrade

Upgrade while idle (no active recording/transcription). Before changing files:

1. Back up `~/.config/shipboard/shipboard.toml` (and any systemd drop-ins you
   rely on).
2. Stop the old version with its original supervisor before replacing it:
   `shipboard stop`, or `systemctl --user stop shipboard` if you use the
   service. Issue #36 changed lock paths, so do not run old and new daemons at
   once.
3. Inspect explicit locks/state: daemon/record locks live under
   `$XDG_RUNTIME_DIR/shipboard/` (or `/tmp/shipboard-<uid>/` when
   `XDG_RUNTIME_DIR` is unset), while state/logs/failed audio live under
   `~/.local/state/shipboard/`. Remove only stale lock files after confirming no
   Shipboard process is running.
4. Inspect config before restart: proxy URLs (old examples used port `10300`;
   current default is `10301`), key bindings, and all Enter/wake settings
   (issue #81). Keep local-only setups on `127.0.0.1` unless you intentionally
   use a trusted remote proxy.

Install the new reviewed artifact, then refresh rendered units:

```bash
pipx install --force ./dist/shipboard-<new-version>-py3-none-any.whl
shipboard backend up --host 127.0.0.1   # or your explicit trusted host; rewrites proxy/idle-stop/daemon units
systemctl --user daemon-reload
systemctl --user restart shipboard       # or: shipboard restart
```

After upgrade, run one matching daemon/CLI version and verify:

```bash
shipboard doctor
shipboard status -v
```

Do a manual copy-only check in a scratch field (no auto Enter): one short
dictation should transcribe, copy the transcript, and inject no keys. Test on a
clean desktop before sign-off.

**Rollback:** stop the new version, reinstall the previous reviewed package or
wheel (`pipx install --force ./<previous-wheel>.whl`), restore the backed-up
TOML and any rendered units/drop-ins under `~/.config/systemd/user/`, run
`systemctl --user daemon-reload`, then start the old version with its original
supervisor (`systemctl --user restart shipboard` or `shipboard restart`) and
repeat `doctor`/`status -v`/copy-only checks. Preserve existing
tag `v0.1.0`; do not move or delete it.


## Real-time microphone dictation

With [TinyASR](contrib/tinyasr/README.md) configured, add
`wakeword_realtime = "real time"` alongside your other wake phrases or bind
`realtime_send` to a tap, hold or toggle. Enable wake detection for voice use.
Use a distinctive phrase to avoid unintended sends. Settings are available in
`shipboard setup`. Restart after editing TOML.

Each new hypothesis replaces the current draft, including corrections and
deletions. Slow editors skip obsolete drafts. At release Shipboard copies
the complete result and reconciles the field once. With `both_send_enter`
enabled it requests the field's own Activate action once, even if the draft
already matches. No global keys are sent for this mode.

By default, inline editing requires Niri and a focused plain text field exposing AT-SPI
Text and EditableText through the window's process. The helper uses
`/usr/bin/python3` with PyGObject and Atspi 2.0. It reads up to 65,536
characters of surrounding text in memory to check the caret, selection and
both sides of the draft. It never logs that text. GTK entries can support
this. Expect clipboard-only delivery in terminals, browser processes without
a matching accessible field, other compositors and unsupported editors.
If a check fails or Activate is unavailable, review any existing draft before
pasting. Ordinary recording and manual paste still use the configured shortcut.

Keep focus and the cursor still. Checks are snapshots, so movement away and
back between checks can be missed. AT-SPI deletion and insertion are separate
calls. Concurrent edits or application failure can interrupt a replacement.
Shipboard stops on uncertainty and never retries a failed operation.

TinyASR buffers up to 64 microphone chunks while the decoder is busy.
Stopping at capacity still lets the decoder process every queued chunk.
If another chunk arrives while full, Shipboard skips final delivery and
tries to save the recording for `shipboard retry`. Check any draft already
inserted before pasting the recovered transcript.

### Experimental Wayland preedit on Niri

With TinyASR set up, run `SHIPBOARD_REALTIME_IME=1 shipboard restart`
for a detached daemon. For a service, set the variable in its environment.
Restart without the variable to revert. **Use only without another input
method**. A competing connection disrupted the active IME in nested Niri
26.04. Start with a scratch document and Enter disabled.

For `realtime_send`, Shipboard tries input-method-v2 before AT-SPI,
including hold bindings with `both_send_enter` enabled.
The application must enable text-input-v3. In a fresh VSCodium process,
`--ozone-platform=wayland --enable-wayland-ime --wayland-text-input-version=3`
worked in an isolated session. **Editors can autosave interim drafts**.
GTK 3 and Qt 6 entries received revisions. Kitty and Alacritty received
protocol events. Brave Origin did not activate in the test session.

The IME sends one final commit. For automatic submission, Shipboard must
also identify the original AT-SPI field before preview. After Wayland sync,
it checks that field for the exact insertion and caret, checks focus again
and requests Activate once. If confirmation is unavailable or late, check
the result and submit manually. Existing AT-SPI Enter settings still apply
on fallback. Once bound to a field, Shipboard
stops inline updates on reported focus loss, password/PIN or sensitive
hints, or protocol failure. A reported selection or change to the caret or
surrounding text also blocks insertion. Clients can omit these reports.
If the IME loses its target during setup, delivery stays clipboard-only.
The final transcript still goes to the clipboard. Drafts show up to the
last 4,000 UTF-8 bytes. Longer finals stay on the clipboard. Check the
field before pasting because Wayland does not confirm application edits.

## Live playback transcription

Select `live_engine = "tinyasr"` in TOML for both playback hotkeys and
`shipboard live`, or use `shipboard live --engine tinyasr --language ru`.
TinyASR uses your local `tinyasr_dir` and supports ru, en and uk. With
`live_language = "auto"` it uses `tinyasr_language`. The default engine
is Nemotron. Use `--engine nemotron --language auto` for language detection.
The download instructions below apply to Nemotron.

Run `shipboard live` to transcribe what is playing through the current PipeWire
output. Words appear as you listen. The clipboard holds the session so far,
including the current phrase, which can still change. Press **Ctrl+C** to
finish the last phrase and leave the full transcript ready to paste.

Install the live extra from a checkout. It runs on CPU and needs PipeWire
(`pw-dump` and `pw-record`) and Shipboard's usual clipboard tool. You can skip
Docker, daemon setup and the key relay for this command.

```bash
pipx install '.[live]'           # new installation
# For an existing pipx installation, use this instead
# pipx runpip shipboard install '.[live]'
shipboard live                   # detect the language automatically
shipboard live --language ru     # or specify a language, e.g. en or ru
shipboard live --list-sinks      # * marks the current default output
shipboard live --sink NAME       # use an output from the list
shipboard live --no-copy > notes.txt
shipboard live --paste           # follow the focused window
herdr pane list                  # find the destination pane ID
shipboard live --herdr w1:p2     # replace w1:p2 with that ID
```

The first run downloads the [multilingual Nemotron 3.5 streaming model](https://k2-fsa.github.io/sherpa/onnx/nemo/nemotron-streaming.html)
(475 MB) and verifies its checksum. Use `shipboard live --download` to cache it
ahead of time in `$XDG_DATA_HOME/shipboard/models` (normally under
`~/.local/share`). Audio stays in memory and recognition runs locally.

Only playback outputs are selectable. The command ignores the microphone
and `record_target`. It stays on the selected output and stops if that device
disappears. Restart it to follow a change of speakers or headphones.

Choose one destination. Both input modes append each completed phrase once,
with a trailing space and **without Enter**, even if dictation normally submits.
You see partial words in the terminal while the recognizer waits for a pause.
Ctrl+C flushes the last phrase. Redirected stdout contains only completed
phrases, one per line.

- **Default** keeps the growing transcript on the clipboard.
- **`--paste`** puts each new phrase on the clipboard and sends Shipboard's
  configured paste shortcut to whichever window has focus at that moment.
  Keep the destination focused, including during shutdown. For an editor that
  expects Ctrl+V, use `SHIPBOARD_PASTE_COMBO=ctrl+v shipboard live --paste`.
- **`--herdr PANE_ID`** uses `herdr pane send-text` directly. Run it from a
  different pane in the same Herdr session as your target. You can switch
  windows without changing the destination. If delivery fails, Shipboard
  stops without retrying or switching to the active window.
- **`--no-copy`** prints only.

The default and `--paste` reserve Shipboard's recording lock to avoid clipboard
conflicts. With `--herdr` and `--no-copy`, dictation and the clipboard remain
available.

## STT: the whisper container

The container is **not** running all the time:

1. The **wake proxy** (port 10301) accepts requests; the first request does
   `docker start whisper-local` and waits for `/health`, then relays.
2. Every request **touches an idle marker** (`/tmp/whisper-local-last-use`).
3. The **idle-stop timer** checks every minute: if the container is running
   and the marker is older than `WHISPER_IDLE_SECONDS` (default 300 s), it
   runs `docker stop`. Result: zero VRAM footprint while you're not talking.

So from the daemon's point of view STT is just two URLs:

```toml
whisper_url        = "http://100.64.0.1:10301/inference"
whisper_health_url = "http://100.64.0.1:10301/health"
whisper_container  = "whisper-local"
```

Tune the model via compose environment (`WHISPER_MODEL`, `WHISPER_LANGUAGE`,
`WHISPER_BEAM`, VAD knobs — see `shipboard/assets/docker-compose.yml`).
Check health directly: `curl 127.0.0.1:10302/health`.

### Remote use (Tailscale, optional)

`backend up` listens on this machine's tailnet IP when `tailscale` reports
one, so other devices can transcribe through your GPU; point their
`whisper_url` at `http://<tailnet-ip>:10301/inference`. Without a tailnet it
falls back to `127.0.0.1`. Pin it explicitly:

```bash
shipboard backend up --host 100.64.0.1 --port 10301
```

The unit is rewritten on every `backend up`; values that must survive that
belong in a drop-in:
`~/.config/systemd/user/whisper-tailnet-proxy.service.d/override.conf`.

## Keys

Triggers are plain evdev keys read directly by the daemon (the compositor
only has to *swallow* them so they don't leak into apps — see
Troubleshooting). Keys are configured as `[[key_bind]]` tables in
`~/.config/shipboard/shipboard.toml`, or interactively in `shipboard setup`
(Keys screen — press the key you want to bind and it gets captured).

**Permissions.** Reading `/dev/input` needs more than a normal user has. Prefer
the [key relay](contrib/key-relay/README.md) (`sudo contrib/key-relay/install.sh
--keys rightalt`): a sandboxed system service that passes on only your trigger
keys. Joining the `input` group works too, but it lets every program you run
read everything you type.

```toml
[[key_bind]]
key = "pause"            # evdev name, with or without the KEY_ prefix
tap = "record"           # short press  ("" = nothing)
hold = "record_send"     # held >= hold_threshold  ("" = nothing)
toggle = ""              # press-start / press-stop (overrides tap)
double_tap = ""          # second press within double_tap_window ("" = off)
double_tap_window = 0.2  # seconds, measured from the first release
hold_threshold = 0.25    # seconds
```

| Field | Meaning |
|---|---|
| `key` | evdev key name: `pause`, `scrolllock`, `f13`, `rightalt`, … (`""` disables the binding) |
| `tap` | action on a short press: `record` / `record_send` / `paste` / `live` / `live_paste` / `realtime_send` |
| `hold` | action when held past `hold_threshold` |
| `toggle` | action toggled by presses (overrides `tap` when set) |
| `double_tap` | action on the second press; runs through the `toggle` lifecycle (`""` disables it) |
| `double_tap_window` | double-tap recognition window, seconds (default `0.2`) |
| `hold_threshold` | tap vs hold boundary, seconds |

Actions: `record` → transcribe → clipboard; `record_send` → transcribe →
clipboard → paste (+Enter per the flags below); `paste` → paste current
clipboard (+Enter per `send_enter`).

**Right Alt example: tap to paste while idle, hold to record until release,
double-tap to start recording and tap once to stop.**

```toml
[[key_bind]]
key = "rightalt"
tap = "paste"
hold = "record"
double_tap = "record"
double_tap_window = 0.2
hold_threshold = 0.25
```

The window must be greater than zero and at most 5 seconds. The usual
`key_debounce` still filters rapid presses (default 50 ms), so use a longer
window. The first press must be shorter than `hold_threshold` even if no
hold action is set. The normal recording stop guard still applies.

With `double_tap` set, the first short tap is deferred only for
`double_tap_window` seconds after its release so the second press can be
recognized. A second press before the window expires commits the double tap
immediately; the double-tap action runs with the same press-start/press-stop
(`toggle`) semantics as `toggle`, so `double_tap = "record"` starts recording
on the first double tap and stops it on the next without autosend.
With the Right Alt combination above (`tap = "paste"`, `double_tap = "record"`),
pressing Right Alt during that recording stops it immediately on key-down
after the stop guard. Holding the key does not start another recording.
The release and a second click within the double-tap window never paste. The result
goes to the clipboard. A recognized
double tap suppresses both the single-tap and hold actions for that gesture,
including when the second press is held. A press at or after the deadline is a
new gesture: the single tap runs first and the later press behaves normally
(so tap-then-hold outside the window performs tap, then hold). Bindings
without `double_tap` keep immediate single-tap behavior. `toggle` and
`double_tap` cannot be combined on one binding.

**Playback hotkeys** use the streaming model for `live` and `live_paste`.
Set `toggle = "playback"` to record the output until the second press and
copy the result from the configured Whisper server after stopping. This
mode sends the WAV to `whisper_url` and uses `live_language`. Add
`live_language` above the first `[[key_bind]]` table and append the new
binding alongside any microphone bindings. The language defaults to `auto`.

```toml
live_language = "ru"

[[key_bind]]
key = "rightshift"
toggle = "live"
hold = "live_paste"
hold_threshold = 0.25
```

Tap once to stream playback to the clipboard and again to stop. Hold to
paste completed phrases into the focused window without Enter. Release to
finish the last phrase. Both modes keep listening through pauses until
stopped or `max_hold` expires. They never start the microphone silence watcher.
The relay must forward both keys (e.g. `--keys rightalt,rightshift`).
Modifier keys also trigger when used in shortcuts or while typing.

**Tap = one-press dictation.** A tap — and likewise a quick press on a bind
with `toggle` set (toggle overrides `tap`, so that press *is* the toggle) —
starts recording with no release to stop it, so the recording auto-finishes
after `tap_stop_silence` seconds of quiet (default: same as
`wakeword_stop_silence`; `0` disables). Set it to 0 only if you want the
latch behaviour (press again to stop). The finish notification names its
trigger and duration — e.g. `Processing speech... (toggle Rightalt, 12s)` —
and says when a recording ran into `max_hold`.

Rules: 1–3 bindings, one action set per key, no overlapping keys.

### Enter after paste (three flags on purpose)

| Option | Meaning |
|---|---|
| `send_enter` | global default for every paste |
| `scroll_send_enter` | override for wake paste and `--send` |
| `both_send_enter` | override for `record_send` and `realtime_send` |

## Wake words

If Right Alt is bound to `record` or `record_send`, press it during a
wake-word recording to finish immediately. The wake phrase still determines
whether Shipboard copies or sends the result. Releasing Alt does not start
another recording.

``noise_suppression = true`` routes every capture (wake words, tap/toggle
silence metering and the WAV sent to Whisper) through a small native helper
built from the shipped ``apm_filter.cpp`` on first use. It applies the same
WebRTC AudioProcessing noise suppression Chromium uses for ``getUserMedia``
(noise suppression + high-pass; AEC/AGC stay off — see PR #59 for why a render
reference is unsafe with bridged phone microphones). ``wakeword_stop_silence = 0`` disables wake-recording
auto-stop entirely (finish with Right Alt or the ``max_hold`` cap) for users
who prefer manual stopping over automatic endpointing. The helper needs a C++
compiler and ``webrtc-audio-processing-2`` headers once; no browser or
EasyEffects involvement, and no PipeWire routing changes.

``endpoint_vad = true`` (install the ``vad`` extra) classifies silence by
WebRTC speech detection instead of RMS level for wake and tap/toggle
auto-stop. The recorded audio is unchanged; AEC remains experimental and
is not part of this setting.

Optional hands-free trigger: a sherpa-onnx KWS listener starts recording when
it hears a phrase. Configured in `shipboard setup` (Wake words section) or
directly in the TOML:

```toml
wakeword_enabled = false
wakeword_record = "copy it, take it, grab it, catch it"     # → record
wakeword_send   = "push it, ship it, send it, drop it"      # → record_send
wakeword_paste  = "paste it, insert it, stick it"           # → paste
wakeword_sherpa_threshold = 0.2   # lower = easier to trigger
wakeword_grace = 3.0              # ignore silence right after a trigger
wakeword_stop_silence = 2.5       # seconds of silence end the recording
```

From a checkout, install the wake dependencies and restart the daemon after
setting `wakeword_enabled = true`:

```bash
pipx install '.[wake]'  # new installation
# For an existing pipx installation, use this instead
# pipx runpip shipboard install '.[wake]'
shipboard restart
```

Use `.[live,wake]` for both playback transcription and wake words.
Models are stored in `~/.local/share/shipboard/models/`. Existing installations
can still load dependencies from `~/.local/share/shipboard-venv`.

## Checking an installation

Run `shipboard doctor` to check Python packages, PipeWire devices, key access,
daemon health, wake assets and the local Whisper backend. It reads device
capabilities and the audio graph without capturing audio or injecting keys.
It checks the backend listener over TCP without sending an HTTP request.
A sleeping backend with a working proxy is healthy.

Exit code 0 means the selected checks passed, 1 means something failed or is
missing, and 2 means at least one result is unknown with no confirmed failures.
Live checks follow the configured hotkeys. Package discovery cannot verify
native library compatibility, audio quality or successful inference.

For a manual check, use a copy-only `record` binding with automatic sending
disabled. Start and stop a short dictation, check the clipboard, then compare
`shipboard status -v` and the session log. Repeat with a copy-only wake phrase
if enabled. Confirm one completion per session and no injected keys.

## Daemon logs

```bash
shipboard --log                    # foreground, print and save
shipboard restart                  # detached, with file logging by default
shipboard start --no-log           # disable file logging for this run
shipboard logs                     # show the last 50 lines
shipboard logs -f                  # keep following, Ctrl+C exits the viewer
```

Choose one launch command. Restarting interrupts an active recording.
Detached `start`, `daemon` and `restart` log by default. Use `--no-log` on
each launch to opt out. Foreground runs require `--log` to save a file.
Check `shipboard status` for the active path. The default file is
`~/.local/state/shipboard/daemon.log` next to the state file.
Pass a custom path with `shipboard start --log ~/voice.log` and read it
with `shipboard logs -f ~/voice.log`. The `daemon` alias also accepts
`--log`. Files append across runs and can contain private information.
File logging captures Python stdout and stderr. The active file rotates at
5 MiB and retains three backups (`.1` through `.3`, newest first). Logs use
mode `0600`. The follow command tracks the current file across rotation.
Search for a shared `session=` ID to connect the trigger, stop reason,
processing and delivery result. Elapsed times are seconds since recording began.
For a running systemd service use `journalctl --user -u shipboard -f`.

## CLI reference

| Command | What it does |
|---|---|
| `shipboard daemon` (alias `start`) | run the daemon detached (reports if already running) |
| `shipboard stop` | SIGTERM to all daemon processes |
| `shipboard restart` | restart via systemd if installed, else respawn detached |
| `shipboard doctor` | read-only installation and service checks |
| `shipboard status` | daemon / STT / keys / configured and actual wake listener state |
| `shipboard status --verbose` | last audio read, recording trigger, elapsed time, limit and silence progress |
| `shipboard setup` | numbered CLI dialog (sections: STT, Recording, Send, Keys, Wake words, Platform) |
| `shipboard tui` (alias `setup-tui`) | full-screen curses setup: `↑/↓` navigate · `Enter` edit · `s` save · `t` test STT · `p` compositor bind snippets · `r` restart daemon · `q` quit |
| `shipboard config` | interactive TOML editor |
| `shipboard live` | stream playback to the terminal and clipboard until Ctrl+C |
| `shipboard process PATH` | transcribe an already-recorded file to stdout (`--copy` to clipboard) |
| `shipboard retry` (`--list`) | re-transcribe the newest recording kept after an STT failure (`~/.local/state/shipboard/failed/`, newest 10 kept) and copy it |
| `shipboard --seconds N` | one-shot: record N seconds, transcribe |
| `shipboard --file PATH` | one-shot: transcribe an audio file |
| `shipboard --send` | one-shot: paste clipboard + Enter |
| `shipboard --no-copy` | with `--file`/`--seconds`: print instead of copying |
| `shipboard --timestamps[=json]` | with `process`/`--file`: emit per-segment timings |

`process` is the one to reach for on anything already on disk — it writes to
stdout so it pipes into a file or another tool, never silently succeeds (a
failed transcription is a non-zero exit plus a message on stderr), and scales
its HTTP timeout to the audio length, so lectures are not cut off at the old
fixed 120 s. It also refreshes the whisper idle marker during the request, so
`whisper-idle-stop.timer` cannot SIGTERM the container mid-transcription.

```sh
shipboard process lecture.wav > lecture.md   # straight into a note
shipboard process lecture.wav --copy         # clipboard instead
```

### Segment timestamps

For anything that has to line audio up with something else — subtitles,
frame-to-paragraph binding, alignment:

```sh
shipboard process lecture.wav --timestamps          # [hh:mm:ss] text per line
shipboard process lecture.wav --timestamps json     # raw segments array
```

Times are **seconds** as floats under the hood, rendered as `[hh:mm:ss]`.
Stripping the `[hh:mm:ss] ` prefixes from the text form and re-joining with
spaces reproduces the normalized transcript. The `json` form additionally
carries per-word `start`/`end`, plus `tokens`, `temperature` and `avg_logprob`
per segment — which is what makes a downstream alignment check possible rather
than a guess.

Two implementation facts worth knowing, both measured rather than documented:

- whisper.cpp answers the **default** `response_format=json` with
  `{"text": ...}` and nothing else. Segments only appear under
  `verbose_json`, which shipboard requests exclusively on this path — the plain
  transcript request is byte-for-byte what it always was.
- A server or proxy that ignores `verbose_json` makes this path fail loudly
  with a message naming the format, rather than quietly returning a transcript
  with no timings attached.

State lives in `~/.local/state/shipboard/state.json`; personal config in
`~/.config/shipboard/shipboard.toml` (created/edited by `setup`; never
committed). Every TOML option also has an env override — see the defaults at
the top of `src/shipboard/config.py`.

## Troubleshooting

**Pressing the trigger key types garbage like `[57362u` into TUIs.**
The compositor must swallow the keys (bind them to a no-op); the daemon still
sees them via evdev. `shipboard setup` / `shipboard tui` (`p`) prints the
snippets:

```kdl
// niri — KDL comments use //
Pause repeat=false { spawn "true"; }
Scroll_Lock repeat=false { spawn "true"; }
```

```ini
# Hyprland
bind = , Pause, exec, true
bind = , Scroll_Lock, exec, true
```

**"trigger keys not found on evdev" / "keys off".** The daemon can't read any
keyboard that has a bound key. Install the [key relay](contrib/key-relay/README.md)
with the keys from your `[[key_bind]]` tables, then check
`journalctl -u shipboard-key-relay` lists your keyboards. After changing keys in
`shipboard.toml`, run `install.sh --keys ...` again with the new list.

**Checking without waking Whisper.** `shipboard backend status` checks the
proxy TCP listener without sending HTTP. In JSON, `url.reachable` means a
TCP connection succeeded. On hosts with whisper-guard, status checks the
guard units, startup condition and presence of a `whisper-server` process.
It cannot confirm container exit codes, model files or HTTP health in this
mode. A Strata block returns a nonzero status until the model server exits.

**The container doesn't wake.** `shipboard backend status` says which link is
broken (container down / model absent / proxy unit inactive / URL
unreachable). Raw checks: `curl 127.0.0.1:10302/health` for the container and
`systemctl --user status whisper-tailnet-proxy` for the proxy.

**VRAM is still used after idle.** The idle-stop timer fires every minute; the
container stops after `WHISPER_IDLE_SECONDS` (default 300) with no requests.
A manually started container always gets a 5-minute grace period first.

**Wake words seem stuck.** Run `shipboard status -v`. Listening requires a
successful audio read within three seconds. Stale reads can also mean the
wake thread is busy transcribing. Check the last state before restarting.
During capture, RMS at or above the threshold resets the quiet timer.
Both values are normalized to full scale. The `wakeword_silence_level`
setting (divide by 32768) affects wake, tap and toggle. Wake ignores quiet
during grace. Speech ends tap/toggle grace early. A gap longer than three
80 ms frames resets quiet progress. Hold remains release-controlled.
Unknown means no recent measurement is available for that mode.

**Dictation gets cut mid-speech.** Check `tap_stop_silence` /
`wakeword_stop_silence` (silence windows) and `max_hold` (absolute cap)
against how long you actually pause.

## Credits

- [whisper.cpp](https://github.com/ggml-org/whisper.cpp) and its
  `ghcr.io/ggml-org/whisper.cpp:main-vulkan` image
- [Silero VAD](https://github.com/snakers4/silero-vad) for voice activity
  detection
- [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) for keyword spotting

## License

MIT


## Recording while Whisper is busy

The daemon accepts a new dictation once the previous recorder has stopped
and handed off its WAV. One worker transcribes recordings in order. It
finishes copying, pasting and optionally pressing Enter for each result
before starting the next request. Automatic paste targets the window focused
**at delivery time**. Use copy-only bindings when switching windows.

- Set `stt_queue_max` in the STT / whisper setup section or above the first
  `[[key_bind]]` table. The default is 4 and the minimum is 1. Each capture
  reserves one slot through delivery. If all slots are taken, Shipboard
  refuses the next recording before opening the microphone and sends a
  notification. A value of 1 disables overlapping capture and processing.
- `shipboard status` shows capture and processing independently. Queue depth
  includes the active job and waiting jobs. A recording being finalized
  still occupies the capture slot. Playback hotkeys ignore presses buffered
  during playback transcription. Microphone capture can continue.
- Once the recorder stops, the next capture can start while earlier jobs
  are delivering. A trigger that fires during recorder teardown is refused.
  Press again after the stopping notice. No delayed recording starts on release.
- Real-time drafts wait for all earlier jobs to finish. Only the newest
  pending hypothesis is retained. If recording ends first, only the final
  result is delivered in queue order. Manual paste is unavailable while
  any real-time session is active or queued. Use matching daemon and CLI
  versions so both respect the draft lock.
- To check overlap, use an isolated scratch editor with `both_send_enter`
  off. Record three distinct short holds in quick succession, then repeat
  with Enter on. Check order, one submission per successful hold with Enter
  on, and no stray draft fragments. On Niri switch windows during the wait
  and verify that the next result is copied without injection.
- Key and wake paste and `shipboard --send` explicitly paste the **current
  clipboard**. They can run during ordinary recognition, even if it still
  contains an earlier result. They wait for an ongoing clipboard transaction.
  Clipboard-writing live sessions, one-shot recording, `process` and `retry`
  require exclusive access and cannot overlap daemon dictation. Output-only
  live streaming can continue.
- Recognition and copy failures retain private audio for `shipboard retry`
  when storage is available. Empty clips and unrecognized speech are skipped.
  A failed paste leaves the copy available. Shipboard never retries a send
  automatically.
- On orderly shutdown, the daemon stops admission, discards unfinished and
  queued recordings and checks cancellation before copying and sending.
  It waits for active I/O and cleanup. An HTTP request already running uses
  the normal duration-scaled timeout (120-second minimum). There is no
  fixed shutdown deadline. An external action already started cannot be
  undone. Forced termination can leave temporary audio behind.

### Manual acceptance

On an isolated test desktop, enable noise suppression and VAD, choose
copy-only bindings and use a slow Whisper endpoint. Record A, B and C in
quick succession and check status and clipboard order. Fill the queue and
check the refusal notice. Test explicit paste with a harmless clipboard
during recognition. Repeat with automatic paste in a scratch editor, first
without Enter, then with Enter. Verify playback readiness, live exclusion,
failed audio recovery and shutdown during both capture and recognition.
