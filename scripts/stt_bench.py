"""Compare Whisper models served by Lemonade on Hebrew, English and mixed Hebrew/English clips.

    uv run python -I scripts/stt_bench.py CLIPS_DIR OUT.json --model Whisper-Large-v3-Turbo \
        --model user.Whisper-Large-v3-Turbo-ivrit --language auto --language he

CLIPS_DIR holds sub-folders (he, en, mixed, ...) each with WAV files and a meta.json list of
{"file", "ref", "lang"}. Prints word error rate per model/language/set and the mean request time.
"""

from __future__ import annotations

import argparse
import json
import re
import time
import unicodedata
from pathlib import Path

import httpx

_PUNCT = re.compile(r"[^\w\s']|_")


def normalize(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))  # drop niqqud / accents
    text = text.replace("־", " ").replace("״", "").replace("׳", "'").lower()
    text = _PUNCT.sub(" ", text).replace("'", "")
    return text.split()


def edit_distance(ref: list[str], hyp: list[str]) -> int:
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i] + [0] * len(hyp)
        for j, h in enumerate(hyp, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h))
        prev = cur
    return prev[-1]


def transcribe(client: httpx.Client, model: str, wav: bytes, language: str) -> tuple[str, float]:
    if model.startswith("route:"):
        # "route:GENERAL>HEBREW": GENERAL transcribes and detects the language; Hebrew speech is redone by HEBREW.
        general, hebrew = model[6:].split(">")
        started = time.perf_counter()
        resp = client.post("/audio/transcriptions", data={"model": general, "response_format": "verbose_json"},
                           files={"file": ("a.wav", wav, "audio/wav")})
        resp.raise_for_status()
        body = resp.json()
        # The user speaks Hebrew or English: anything not detected as English (Hebrew, or a
        # misdetection such as Arabic/Yiddish) goes to the Hebrew model.
        if body.get("detected_language") in ("english", "en"):
            text = " ".join((body.get("text") or "").replace("\n", "").split())
            return text, time.perf_counter() - started
        text, _ = transcribe(client, hebrew, wav, "he")
        return text, time.perf_counter() - started
    data = {"model": model, "response_format": "json"}
    if language != "auto":
        data["language"] = language
    started = time.perf_counter()
    resp = client.post("/audio/transcriptions", data=data, files={"file": ("a.wav", wav, "audio/wav")})
    elapsed = time.perf_counter() - started
    resp.raise_for_status()
    # whisper-server ends each segment with "\n" and segments can split a word ("C\nuisines");
    # a new word always starts with its own space, so drop the newlines rather than turning them into spaces.
    return " ".join((resp.json().get("text") or "").replace("\n", "").split()), elapsed


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("clips", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--model", action="append", required=True)
    ap.add_argument("--language", action="append", default=None)
    ap.add_argument("--sets", default="he,en,mixed,codeswitch")
    ap.add_argument("--server", default="http://localhost:13305/v1")
    args = ap.parse_args()
    languages = args.language or ["auto"]
    client = httpx.Client(base_url=args.server, timeout=300)
    results = []
    for model in args.model:
        transcribe(client, model, (args.clips / "warm.wav").read_bytes(), "auto")  # load / warm up
        for language in languages:
            for name in args.sets.split(","):
                folder = args.clips / name
                if not (folder / "meta.json").exists():
                    continue
                errors = words = 0
                times = []
                for item in json.loads((folder / "meta.json").read_text(encoding="utf-8")):
                    text, secs = transcribe(client, model, (folder / item["file"]).read_bytes(), language)
                    ref = normalize(item["ref"])
                    err = edit_distance(ref, normalize(text))
                    errors += err
                    words += len(ref)
                    times.append(secs)
                    results.append({"model": model, "language": language, "set": name, "file": item["file"],
                                    "ref": item["ref"], "hyp": text, "wer": err / max(1, len(ref)),
                                    "secs": round(secs, 3), "dur": item.get("dur")})
                print(f"{model:40s} lang={language:4s} {name:10s} WER={errors / max(1, words):6.1%} "
                      f"mean={sum(times) / len(times):.2f}s n={len(times)}", flush=True)
    args.out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
