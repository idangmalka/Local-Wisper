"""Speech to text through the local Lemonade server (Whisper on the NPU)."""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from pathlib import Path

import httpx
import numpy as np

from . import dictionary
from .audio import SAMPLE_RATE, to_wav
from .config import Config

log = logging.getLogger(__name__)

MAX_PROMPT_CHARS = 600  # about 150-200 tokens of names and jargon, inside Whisper's 224-token prompt

_SERVER_EXE = Path(os.environ.get("LOCALAPPDATA", "")) / "lemonade_server" / "bin" / "LemonadeServer.exe"


class SpeechError(Exception):
    pass


def whisper_prompt(vocabulary: str, words: list[str]) -> str:
    """Comma-separated vocabulary for Whisper's prompt, capped at MAX_PROMPT_CHARS.

    Whisper reads at most ~224 prompt tokens and drops the start of a longer prompt, so
    the config line comes first and dictionary words are added only while they fit.
    """
    prompt = vocabulary.strip().strip(",").strip()
    seen = {item.strip().lower() for item in prompt.split(",")}
    skipped = 0
    for word in words:
        if word.lower() in seen:
            continue
        candidate = f"{prompt}, {word}" if prompt else word
        if len(candidate) > MAX_PROMPT_CHARS:
            skipped += 1
            continue
        prompt = candidate
        seen.add(word.lower())
    if skipped:
        log.warning("Whisper prompt is full; %d dictionary words left out of it (Claude still gets them)", skipped)
    return prompt


# Detected languages that go to the Hebrew model. Stock Whisper sometimes labels Hebrew speech
# as Arabic or Yiddish (once it even wrote Hebrew in Arabic script).
_HEBREW_LIKE = {"he", "hebrew", "yi", "yiddish", "ar", "arabic"}


class Transcriber:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        # One lock per model: requests to the same model queue up, but a dictation on the GPU
        # never waits behind a meeting chunk that is running on the NPU.
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        # First request after a model load can take a while; later ones are fast.
        self._http = httpx.Client(base_url=cfg.server, timeout=httpx.Timeout(180.0, connect=3.0))
        self._prompt_cache: tuple[float, str] = (-1.0, "")

    def is_up(self) -> bool:
        try:
            return self._http.get("/health", timeout=3.0).status_code == 200
        except httpx.HTTPError:
            return False

    def ensure_server(self, wait: float = 40.0) -> None:
        """Start Lemonade if it is not answering, then wait for it."""
        if self.is_up():
            return
        if not _SERVER_EXE.exists():
            raise SpeechError(f"Lemonade Server is not running and was not found at {_SERVER_EXE}")
        log.info("Starting Lemonade Server")
        subprocess.Popen([str(_SERVER_EXE)], creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW,
                         close_fds=True)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if self.is_up():
                return
            time.sleep(0.5)
        raise SpeechError("Lemonade Server did not start in time")

    def _prompt(self) -> str:
        """The vocabulary line plus the dictionary words, rebuilt whenever the dictionary file changes."""
        try:
            mtime = dictionary.DICTIONARY_FILE.stat().st_mtime
        except OSError:
            mtime = 0.0
        if mtime != self._prompt_cache[0]:
            words = dictionary.load()["words"] if mtime else []
            self._prompt_cache = (mtime, whisper_prompt(self._cfg.vocabulary, words))
        return self._prompt_cache[1]

    def _lock_for(self, model: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(model, threading.Lock())

    def _request(self, wav: bytes, model: str, language: str, verbose: bool = False) -> dict:
        """One transcription request. `verbose` adds the detected language (never send it to
        an NPU model: verbose_json crashes the NPU whisper-server)."""
        data = {"model": model, "response_format": "verbose_json" if verbose else "json"}
        if language and language != "auto":
            data["language"] = language
        if prompt := self._prompt():
            data["prompt"] = prompt
        try:
            with self._lock_for(model):
                resp = self._http.post("/audio/transcriptions", data=data,
                                       files={"file": ("speech.wav", wav, "audio/wav")})
        except httpx.HTTPError as exc:
            raise SpeechError(f"Could not reach Lemonade at {self._cfg.server}: {exc}") from exc
        if resp.status_code != 200:
            raise SpeechError(f"Lemonade returned {resp.status_code}: {resp.text[:300]}")
        body = resp.json()
        # Whisper ends each segment with a newline, and segments can break inside a word
        # ("C\nuisines"); every new word already starts with a space, so just drop them.
        body["text"] = " ".join((body.get("text") or "").replace("\n", "").split())
        return body

    def _is_hebrew(self, body: dict) -> bool:
        detected = str(body.get("detected_language") or body.get("language") or "").lower()
        probs = body.get("language_probabilities") or {}
        return detected in _HEBREW_LIKE or (isinstance(probs, dict) and probs.get("he", 0) >= 0.3)

    def transcribe_wav(self, wav: bytes, language: str | None = None, quick: bool = False) -> str:
        """Transcribe with the dictation model. With a Hebrew model configured, recordings
        detected as Hebrew are transcribed again by it (English stays on the stock model,
        which is far better at English). `quick` skips that second pass (live preview)."""
        language = language or self._cfg.language
        hebrew = self._cfg.hebrew_model
        if hebrew and language == "he":
            return self._request(wav, hebrew, "he")["text"]
        if not hebrew or quick or language != "auto":
            return self._request(wav, self._cfg.stt_model, language)["text"]
        first = self._request(wav, self._cfg.stt_model, "auto", verbose=True)
        if not self._is_hebrew(first):
            return first["text"]
        try:
            return self._request(wav, hebrew, "he")["text"]
        except SpeechError as exc:
            log.warning("Hebrew model failed, keeping the stock transcript: %s", exc)
            return first["text"]

    def transcribe(self, samples: np.ndarray, quick: bool = False) -> str:
        return self.transcribe_wav(to_wav(samples), quick=quick)

    def transcribe_meeting(self, samples: np.ndarray) -> str:
        """Transcribe a meeting chunk. On the NPU engine the language must be fixed (detecting
        it there doubles the time); Hebrew always goes to the Hebrew model on the GPU, which the
        NPU cannot run. Falls back to the GPU if the NPU model fails (another app can take the NPU)."""
        cfg = self._cfg
        language = cfg.meeting_language or cfg.language
        wav = to_wav(samples)
        if cfg.meeting_engine == "npu" and not (language == "he" and cfg.hebrew_model):
            try:
                return self._request(wav, cfg.npu_model, "en" if language == "auto" else language)["text"]
            except SpeechError as exc:
                log.warning("NPU transcription failed, using the GPU for this chunk: %s", exc)
        return self.transcribe_wav(wav, language=language)

    def warm_up(self) -> None:
        """Load the model now so the first real dictation is not slow."""
        started = time.monotonic()
        silence = to_wav(np.zeros(SAMPLE_RATE // 2, dtype=np.int16))
        self._request(silence, self._cfg.stt_model, "en")
        log.info("Speech model ready in %.1fs", time.monotonic() - started)
        # Also load the other models in use, so the first Hebrew dictation or meeting chunk is not slow.
        extra = [(self._cfg.hebrew_model, "he")]
        if self._cfg.meeting_engine == "npu":
            extra.append((self._cfg.npu_model, "en"))
        for model, language in extra:
            if model:
                try:
                    self._request(silence, model, language)
                except SpeechError as exc:
                    log.warning("Could not load %s: %s", model, exc)
