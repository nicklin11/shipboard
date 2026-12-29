"""Private 16 kHz WAV replay. Only aggregate-friendly measurements go to stdout."""
import argparse
import resource
import wave
from pathlib import Path
from statistics import median
from time import perf_counter as now, process_time, sleep

from shipboard.tinyasr import Engine, Model, Recognition

parser = argparse.ArgumentParser()
parser.add_argument("root", type=Path)
parser.add_argument("files", nargs="+", type=Path)
parser.add_argument("--lang", default="ru")
parser.add_argument("--threads", type=int, default=1)
parser.add_argument("--mode", choices=["fast", "paced", "whisper"], default="fast")
parser.add_argument("--inspect", action="store_true", help="print private transcripts locally")
args = parser.parse_args()
engine = Engine(args.root, args.lang)
if args.mode != "whisper":
    import numpy  # noqa: F401
    start = now()
    engine.model = Model(args.root, args.threads)
    print("load", now() - start)

print("audio wall flush client_cpu chars revisions first cadence")
for path in args.files:
    with wave.open(str(path)) as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (16000, 1, 2):
            raise ValueError("expected 16 kHz mono PCM16")
        data = wav.readframes(wav.getnframes())
    times = []
    previous = None

    def preview(value):
        global previous
        if value and value != previous:
            times.append(now() - start if args.mode == "paced" else offset + now() - push)
            previous = value

    cpu = process_time()
    start = now()
    if args.mode == "whisper":
        from shipboard.stt import transcribe
        release = start
        text = transcribe(path)
    elif args.mode == "paced":
        worker = Recognition(engine, preview)
        worker.start()
        for i in range(0, len(data), 2560):
            frame = data[i:i+2560]
            sleep(max(0, start + (i + len(frame)) / 32000 - now()))
            worker.feed(frame)
        release = now()
        text = worker.finish()
    else:
        with engine.model.session(args.lang) as stream:
            for i in range(0, len(data), 3200):
                offset = min(i + 3200, len(data)) / 32000
                push = now()
                preview(stream.update(data[i:i+3200]))
            release = now()
            text = stream.update()
    end = now()
    intervals = [b - a for a, b in zip(times, times[1:])]
    print(len(data)/32000, end-start, end-release, process_time()-cpu, len(text),
          len(times), times[0] if times else None, median(intervals) if intervals else None,
          flush=True)
    if args.inspect:
        print(text)
engine.close()
print("client_peak_kib", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
