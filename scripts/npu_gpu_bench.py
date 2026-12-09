"""Measure Whisper on the NPU and the GPU at the same time through Lemonade.

    uv run python -I scripts/npu_gpu_bench.py CLIPS_DIR --npu user.Whisper-Large-v3-Turbo-NPU \
        --gpu Whisper-Large-v3-Turbo

CLIPS_DIR is a folder of 16 kHz mono WAV files with real speech (any language). The script
builds 3/5/10/15/22 s clips from them, then reports:
  1. latency per clip length on each model (idle system),
  2. back-to-back throughput on the NPU (meeting-sized 15 s chunks),
  3. GPU latency for a 5 s dictation while the NPU is kept busy,
  4. CPU time used by each whisper-server process.
"""

from __future__ import annotations

import argparse
import io
import statistics
import subprocess
import threading
import time
import wave
from pathlib import Path

import httpx
import numpy as np

RATE = 16000


def read(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        raw = w.readframes(w.getnframes())
        if w.getsampwidth() == 4:
            return (np.frombuffer(raw, dtype=np.int32) >> 16).astype(np.int16)
        return np.frombuffer(raw, dtype=np.int16)


def to_wav(x: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(x.astype(np.int16).tobytes())
    return buf.getvalue()


def post(client: httpx.Client, model: str, wav: bytes) -> float:
    started = time.perf_counter()
    resp = client.post("/audio/transcriptions", data={"model": model, "response_format": "json", "language": "en"},
                       files={"file": ("a.wav", wav, "audio/wav")})
    resp.raise_for_status()
    return time.perf_counter() - started


def server_cpu_seconds() -> dict[str, float]:
    """Total CPU seconds of each whisper-server.exe, keyed by its backend folder (npu / vulkan)."""
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='whisper-server.exe'\" | ForEach-Object { "
          "$p = Get-Process -Id $_.ProcessId; '{0}|{1}' -f $_.CommandLine, $p.TotalProcessorTime.TotalSeconds }")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, check=False).stdout
    result = {}
    for line in out.splitlines():
        cmd, _, secs = line.rpartition("|")
        kind = "npu" if "\\npu\\" in cmd else "vulkan" if "\\vulkan\\" in cmd else "other"
        result[kind] = result.get(kind, 0.0) + float(secs or 0)
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("clips", type=Path)
    ap.add_argument("--npu", required=True)
    ap.add_argument("--gpu", required=True)
    ap.add_argument("--server", default="http://localhost:13305/v1")
    args = ap.parse_args()
    speech = np.concatenate([read(p) for p in sorted(args.clips.glob("*.wav"))])
    clips = {secs: to_wav(speech[: secs * RATE]) for secs in (3, 5, 10, 15, 22)}
    client = httpx.Client(base_url=args.server, timeout=300)
    for model in (args.npu, args.gpu):
        post(client, model, clips[3])  # warm

    print("1. latency by clip length (median of 3)")
    print("| clip | NPU s | GPU s |")
    for secs, wav in clips.items():
        npu = statistics.median(post(client, args.npu, wav) for _ in range(3))
        gpu = statistics.median(post(client, args.gpu, wav) for _ in range(3))
        print(f"| {secs} s | {npu:.2f} | {gpu:.2f} |", flush=True)

    print("2. NPU back-to-back, 10 x 15 s chunks")
    cpu0 = server_cpu_seconds()
    started = time.perf_counter()
    times = [post(client, args.npu, clips[15]) for _ in range(10)]
    wall = time.perf_counter() - started
    cpu1 = server_cpu_seconds()
    print(f"   per chunk {statistics.mean(times):.2f} s (min {min(times):.2f}, max {max(times):.2f}); "
          f"{150 / wall:.1f}x real time; NPU whisper-server CPU {cpu1.get('npu', 0) - cpu0.get('npu', 0):.1f} s "
          f"over {wall:.1f} s wall", flush=True)

    print("3. GPU 5 s dictation latency, NPU idle vs NPU busy with 15 s chunks")
    idle = [post(client, args.gpu, clips[5]) for _ in range(5)]
    stop = threading.Event()
    npu_times: list[float] = []

    def hammer() -> None:
        c = httpx.Client(base_url=args.server, timeout=300)
        while not stop.is_set():
            npu_times.append(post(c, args.npu, clips[15]))

    worker = threading.Thread(target=hammer)
    worker.start()
    time.sleep(1.0)
    busy = []
    for _ in range(5):
        busy.append(post(client, args.gpu, clips[5]))
        time.sleep(0.3)
    stop.set()
    worker.join()
    print(f"   GPU idle NPU: median {statistics.median(idle):.2f} s; GPU while NPU busy: median "
          f"{statistics.median(busy):.2f} s (max {max(busy):.2f}); NPU chunks meanwhile "
          f"{statistics.mean(npu_times):.2f} s each", flush=True)

    print("4. GPU back-to-back 10 x 15 s chunks (for comparison)")
    cpu0 = server_cpu_seconds()
    started = time.perf_counter()
    times = [post(client, args.gpu, clips[15]) for _ in range(10)]
    wall = time.perf_counter() - started
    cpu1 = server_cpu_seconds()
    print(f"   per chunk {statistics.mean(times):.2f} s; {150 / wall:.1f}x real time; GPU whisper-server CPU "
          f"{cpu1.get('vulkan', 0) - cpu0.get('vulkan', 0):.1f} s over {wall:.1f} s wall", flush=True)


if __name__ == "__main__":
    main()
