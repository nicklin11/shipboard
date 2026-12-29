# TinyASR microphone validation · issue #65

TinyASR is the intended primary dictation engine. Enable it explicitly during
validation. For persistent use set `tinyasr_dir` to the trusted build directory
and `tinyasr_language` to `ru`, `en` or `uk` above the first `[[key_bind]]`
in shipboard.toml. Environment variables override these settings. Clear the
directory setting and restart to return to Whisper. File processing,
failed-recording retry and batch playback still use Whisper. Live playback
defaults to Nemotron and accepts live_engine = "tinyasr". No gesture or Enter setting changes are required.

## Local build

Use Linux, PipeWire, Rust with edition 2024 support (tested with 1.100.0)
and a Python environment with Shipboard's `tinyasr` extra. Build on the target
CPU. The pinned upstream [license](https://github.com/dkaraush/tinyasr/tree/8bdecc4d2bdd3eb53f3c7961372f8b102ea86dd0)
covers code and models under GPL-3.0-or-later with an app-store exception.
Upstream credits Silero VAD under MIT. This repository ships neither the
library nor weights. Review source and license obligations before distribution.

From the Shipboard checkout, in a separate virtual environment if desired, run

```sh
python -m pip install -e '.[tinyasr]'
export SHIPBOARD_TINYASR_DIR="$HOME/.local/share/shipboard/tinyasr-8bdecc4"
# Skip this subshell if the local build is already installed here.
(
  set -e
  git clone --filter=blob:none --no-checkout https://github.com/dkaraush/tinyasr "$SHIPBOARD_TINYASR_DIR"
  cd "$SHIPBOARD_TINYASR_DIR"
  git sparse-checkout set --no-cone '/Cargo.toml' '/LICENSE*' '/src/' '/models/en-ru-uk.tzf.gz' '/models/silero_vad.onnx.gz'
  git checkout --detach 8bdecc4d2bdd3eb53f3c7961372f8b102ea86dd0
  RUSTFLAGS='-C target-cpu=native' cargo rustc --release --features c-api --lib --crate-type cdylib
  gzip -dk models/en-ru-uk.tzf.gz models/silero_vad.onnx.gz
)
```

Only point this setting at a trusted build. It loads native code into the daemon.

## Compare identical recordings

Use mono 16 kHz PCM16 WAVs. Verify that your configured Whisper URL is local
before sending private audio. Supply files in the same order to each run.

```sh
for mode in fast paced whisper; do
  python contrib/tinyasr/bench.py "$SHIPBOARD_TINYASR_DIR" --mode "$mode" --lang ru /path/to/samples/*.wav
done
```

Times are seconds. Fast mode feeds 100 ms chunks without waiting. Divide total
wall time by audio duration for throughput RTF. Its first partial and cadence
are estimates on the audio timeline. Paced mode feeds the daemon worker in
80 ms frames and measures actual partial times and final latency after the
last enqueue. Whisper uses the configured language and measures the whole
request after capture. CPU and peak RSS refer to the benchmark process only.
Use `--threads 1`, `2` or `4` to compare CPU usage. Use `--inspect` only in
a private terminal to review final transcripts.

## Foreground check

With no other daemon running, use

```sh
SHIPBOARD_TINYASR_LANG=ru SHIPBOARD_SHOW_TRANSCRIPT=1 python -m shipboard
```

Choose one language per run (`ru` by default, `en` or `uk`). The native
session cannot switch languages. Check technical terms and short pauses
before adopting this as the default. Drafts replace the current terminal line
only with transcript display enabled. They never enter logs, state files,
the clipboard or the focused app. Verify tap, toggle, double tap, hold,
cancellation and final words on release using your existing bindings.

Microphone mode uses pw-cat and optional APM at 16 kHz mono. Capture feeds
one bounded recognition queue (64 frames) and a separate meter queue for
tap/toggle silence detection. WAV is retained for existing recovery and
archiving. Each recording gets a new native session on a resident model.
After the source stops, drain the filter and queued samples, finish once and
deliver through the existing clipboard path. Overflow invalidates the result
and keeps the recording for manual retry. No automatic second engine pass.

### Microphone latency (#70)

For a foreground daemon, set `SHIPBOARD_TRACE_LATENCY=1` and
`SHIPBOARD_SHOW_TRANSCRIPT=0`. Keep only stdout lines containing
` latency session=`. Other daemon logs and terminal output are separate
and may be sensitive. Tracing defaults off. Each attempt emits at most
24,000 detail lines plus release and completion. Logging itself can add delay.

Match by session and frame. Times are monotonic microseconds from session
start (add start_us to compare attempts). Capture is the PCM feed after WAV
write, every 2560 bytes at 16 kHz mono s16, normally 80 ms. Compare capture
to dequeue, push to pushed, submitted to preview, final_copy to final_copied and replace_range
to rendered. The latter measures the call only. Frame zero covers session
events and final output. Compare queued to processing for FIFO wait and
drain to final for outstanding previews. Release marks the owner stopping
capture, not a physical key timestamp.

Replay synthetic speech twice per trial around three seconds of silence.
Use a scratch environment with ffmpeg, PyQt6, numpy, evdev and piper-tts
(1.9.3). Run the following from the repository with ROOT pointing to the
TinyASR installation. Piper synthesis can vary between runs.

```sh
python -m piper.download_voices ru_RU-irina-medium
echo 'Сегодня утром мы пошли гулять в парк и увидели большое дерево. На ветке сидела маленькая птица.' |
  python -m piper -m ru_RU-irina-medium.onnx -f fixture.wav
PYTHONPATH=src python contrib/tinyasr/latency.py "$ROOT" 5 fixture.wav > timing.log
```

The offscreen Qt editor uses its own clipboard and synchronous range edits.
`pixels` marks a changed viewport image after editing. This excludes real
hotkeys, microphone, desktop clipboard, compositor and daemon FIFO.
Compare first partial (possibly empty), emit, replace_range and pixels to speech,
pixels to pause/resume, and complete to release. Use the same WAV across trials.
