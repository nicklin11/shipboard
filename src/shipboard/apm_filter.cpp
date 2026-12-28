// Shipboard APM helper: WebRTC AudioProcessing on s16le mono PCM (stdin -> stdout).
// Noise suppression + high-pass only: AEC is off (the capture/render delay of
// some sources, e.g. a phone mic bridged over scrcpy, is unknown, so a render
// reference cannot be aligned reliably) and AGC is off (it lifts background
// between phrases and did not help keyword spotting in local trials).
// Usage: apm_filter <rate_hz> <level: low|moderate|high|veryhigh>
#include <cstdio>
#include <cstring>
#include "api/audio/audio_processing.h"

int main(int argc, char** argv) {
  int rate = argc > 1 ? std::atoi(argv[1]) : 16000;
  const char* lvl = argc > 2 ? argv[2] : "low";
  auto apm = webrtc::AudioProcessingBuilder().Create();
  if (!apm) { std::fprintf(stderr, "apm: create failed\n"); return 1; }
  webrtc::AudioProcessing::Config cfg;
  cfg.echo_canceller.enabled = false;
  cfg.noise_suppression.enabled = true;
  cfg.noise_suppression.level =
      std::strcmp(lvl, "moderate") == 0 ? webrtc::AudioProcessing::Config::NoiseSuppression::kModerate :
      std::strcmp(lvl, "high") == 0 ? webrtc::AudioProcessing::Config::NoiseSuppression::kHigh :
      std::strcmp(lvl, "veryhigh") == 0 ? webrtc::AudioProcessing::Config::NoiseSuppression::kVeryHigh :
      webrtc::AudioProcessing::Config::NoiseSuppression::kLow;
  cfg.high_pass_filter.enabled = true;
  apm->ApplyConfig(cfg);
  if (apm->Initialize() != 0) { std::fprintf(stderr, "apm: init failed\n"); return 1; }
  webrtc::StreamConfig cfg16(rate, 1);
  const int frame = rate / 100;  // APM handles 10 ms frames
  static int16_t in[3840], out[3840];
  while (std::fread(in, sizeof(int16_t), frame, stdin) == (size_t)frame) {
    if (apm->ProcessStream(in, cfg16, cfg16, out) != 0) return 1;
    std::fwrite(out, sizeof(int16_t), frame, stdout);
    std::fflush(stdout);
  }
  return 0;
}
