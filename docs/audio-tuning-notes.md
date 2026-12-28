# Audio endpointing / noise-suppression tests (2026-12-28..29)

Goal: make wake-word dictation usable over loud music on a phone microphone
bridged through scrcpy (PipeWire source `Phone_Microphone`), without global
audio routing changes.

## What was tested

- **AEC (PR #59, draft, not merged):** PipeWire `libpipewire-module-echo-cancel`
  (WebRTC) in monitor mode, reference = built-in output monitor. Synthetic loopback
  test: playback-only false KWS hits dropped 3 -> 0 and reference leakage -26.5 dBFS
  -> -84.2 dBFS. But double-talk (speech mixed over noise) killed near-end recall
  (2 raw hits -> 0 processed; disabling NS/gain/mobile_mode did not recover). Manual
  maintainer trial: wake phrase hard to trigger even when shouting; transcription
  degraded. Likely cause: unknown/variable capture/render delay over the scrcpy
  phone bridge, so AEC subtracts the wrong signal. **Rejected for merge.**

- **WebRTC VAD endpointing (merged, PR #60):** `endpoint_vad=true` classifies
  20 ms subframes and stops on speech absence instead of RMS. Helped at moderate
  music; at loud music with vocals/drums VAD still classified playback as speech,
  so recordings stayed open until `max_hold` or manual stop. Useful, but not enough
  alone over loud music.

- **Native WebRTC APM noise suppression (PR #61):** shipped `apm_filter.cpp` helper
  (same WebRTC AudioProcessing NS as Chromium getUserMedia; NS+high-pass, AEC/AGC
  off). Runs as `pw-cat -> apm_filter -> Shipboard` for KWS, silence metering, and
  the recorded WAV. RNNoise was rejected: Arch `librnnoise` ships no model weights
  and passes audio through unchanged (verified with a C probe). Offline synthetic
  (eSpeak phrases + seeded noise, sherpa KWS): raw noisy 1 hit; APM low 1-2, moderate
  1, high 0 (muffled). Noise-only tail RMS: raw 1208 -> low 606 -> moderate 323 PCM.

- **Adaptive RMS gate (env, rejected):** gate = 1.25 * p90 of idle RMS before trigger.
  Failed in practice: repeated wake attempts contaminated the idle history (gate rose
  to ~0.059, cut speech mid-sentence); a quick re-trigger cleared history (gate 0.0).
  Removed from the branch.

- **wakeword_stop_silence=0 (kept):** disables wake auto-stop; recording ends by
  Right Alt (`wake_key`) or `max_hold`. For users who prefer manual endpointing.

## Controlled A/B matrix (2026-12-29, loud looped music, phone mic over scrcpy)

Reference text read each run:
> В четверг утром я отнес в мастерскую старый велосипед и попросил проверить тормоза,
> заменить цепь и спущенное заднее колесо. Мастер сказал, что к пятнице всё будет
> готово, если не подведут запчасти. Потом я зашёл в магазин за кофе, хлебом и
> молоком, заплатил картой и поехал на вокзал встречать сестру, которая прилетала
> рейсом в полдень.

| # | Mic | NS | silence_level | stop_silence | Wake | Stop | Notes |
|---|---:|---|---:|---:|---|---|---|
| 1 | 100% | moderate | 1000 | 5 s | 1st try | silence (auto), 24.7 s | sent ok; tail words blurred |
| 2 | 150% | moderate | 1000 | 5 s | missed (used Alt hold) | key release, 40.0 s | dirty (music started mid-way); 150% added garbled words/wake harder |
| 3 | 100% | low | 1000 | 5 s | ~9th try | wake_key (manual), 28.9 s | dropped words; no auto-stop |
| 4 | 100% | off | 1000 | 5 s | ~7th try | wake_key (manual), 28.1 s | no auto-stop over loud music |
| 5 | 100% | moderate | 650 | 5 s | triggered | silence (auto), 31.6 s | sent ok; no mid-speech cutoff observed |

Notes: mic 150% (+10.6 dB) clipped the close phone mic and produced nonsense tokens;
100% was cleaner. NS moderate was the main factor for wake recall over loud music.
Lowering `wakeword_silence_level` to 650 compensated for lower mic gain and still
auto-stopped (silence levels ~0.005-0.021 vs threshold 0.031, speech peaks ~0.083).

## Recommended starting config (phone mic, loud background)

```toml
noise_suppression = true
noise_suppression_level = "moderate"
endpoint_vad = false
wakeword_silence_level = 650
wakeword_stop_silence = 5.0
```

Keep microphone gain at 100% unless measured clipping/noise says otherwise.
For music with strong vocals/drums where auto-stop still fails, set
`wakeword_stop_silence = 0` and finish with Right Alt (wake_key stop is supported).

## Open issues

- AEC remains unsolved for scrcpy-bridged phone mic (delay alignment). Revisit
  with a measured render/capture delay or a device with known latency.
- WebRTC VAD classifies vocals/percussion as speech; it is not a music-vs-voice
  separator.
- Re-test on the second microphone (less music bleed expected) before tuning
  further.
