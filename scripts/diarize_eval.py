"""Evaluate local_wisper.diarize.SpeakerTracker on labelled clips.

    uv run --with sherpa-onnx python scripts/diarize_eval.py DIR [DIR ...] [--model FILE] [--threshold 0.5]

Each DIR holds WAV files named <speaker>_<anything>.wav or <speaker>-<anything>.wav. The clips
are fed in a shuffled, interleaved order (like turns in a meeting) and every clip is labelled
online. Reports accuracy (each produced label mapped to its majority true speaker), the number of
speakers found, and CPU time per clip. Optional noise (--snr) and gain changes make it harder.
"""

from __future__ import annotations

import argparse
import random
import re
import sys
import time
import wave
from collections import Counter
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from local_wisper.diarize import SpeakerTracker


def read(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        raw = w.readframes(w.getnframes())
        assert w.getframerate() == 16000 and w.getnchannels() == 1, path
        if w.getsampwidth() == 4:
            return (np.frombuffer(raw, dtype=np.int32) >> 16).astype(np.int16)
        return np.frombuffer(raw, dtype=np.int16)


def degrade(x: np.ndarray, snr_db: float | None, rng: random.Random) -> np.ndarray:
    y = x.astype(np.float32) * rng.uniform(0.3, 1.0)
    if snr_db is not None:
        power = float((y ** 2).mean())
        y = y + np.random.default_rng(rng.randrange(1 << 30)).normal(0, np.sqrt(power / 10 ** (snr_db / 10)), y.shape)
    return np.clip(y, -32768, 32767).astype(np.int16)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("dirs", nargs="+", type=Path)
    ap.add_argument("--model", type=Path)
    ap.add_argument("--threshold", type=float, nargs="+", default=[0.5])
    ap.add_argument("--snr", type=float)
    ap.add_argument("--merge", type=float, help="merge_similar threshold (default: the tracker's)")
    ap.add_argument("--seeds", type=int, default=5)
    ap.add_argument("--speakers", type=int, default=0, help="use only the first N speakers")
    args = ap.parse_args()
    clips = []
    for folder in args.dirs:
        for path in sorted(folder.glob("*.wav")):
            clips.append((re.split(r"[_-]", path.stem)[0], read(path)))
    if args.speakers:
        keep = sorted({s for s, _ in clips})[: args.speakers]
        clips = [c for c in clips if c[0] in keep]
    durs = [len(x) / 16000 for _, x in clips]
    print(f"{len(clips)} clips, {len({s for s, _ in clips})} speakers, {min(durs):.1f}-{max(durs):.1f} s "
          f"(mean {np.mean(durs):.1f} s), snr={args.snr}")
    for threshold in args.threshold:
        accs, found, times, merged_accs, merged_found = [], [], [], [], []
        for seed in range(args.seeds):
            rng = random.Random(seed)
            order = clips[:]
            rng.shuffle(order)
            tracker = SpeakerTracker(model=args.model, threshold=threshold)
            got = []
            for truth, x in order:
                y = degrade(x, args.snr, rng)
                started = time.process_time()
                got.append((truth, tracker.label(y)))
                times.append((time.process_time() - started) / (len(x) / 16000))
            accs.append(score(got))
            found.append(len(tracker.speakers))
            renames = tracker.merge_similar(args.merge)
            merged_accs.append(score([(t, renames.get(g, g)) for t, g in got]))
            merged_found.append(len(tracker.speakers))
        print(f"  threshold {threshold:.2f}: online accuracy {np.mean(accs):.1%} (min {min(accs):.1%}), "
              f"speakers found {Counter(found).most_common()}; after merge_similar {np.mean(merged_accs):.1%} "
              f"(min {min(merged_accs):.1%}) {Counter(merged_found).most_common()}; "
              f"CPU {np.mean(times) * 1000:.1f} ms per s of audio")


def score(got: list[tuple[str, str | None]]) -> float:
    """One-to-one mapping of produced labels to true speakers (greedy on co-occurrence counts),
    so splitting a voice into two labels and merging two voices both count as errors."""
    pairs = sorted(Counter(got).items(), key=lambda kv: -kv[1])
    used_t, used_g, correct = set(), set(), 0
    for (t, g), n in pairs:
        if g is not None and t not in used_t and g not in used_g:
            used_t.add(t)
            used_g.add(g)
            correct += n
    return correct / len(got)


if __name__ == "__main__":
    main()
