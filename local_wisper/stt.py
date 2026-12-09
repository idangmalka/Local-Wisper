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


class Transcriber:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._lock = threading.Lock()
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

    def transcribe_wav(self, wav: bytes) -> str:
        data = {"model": self._cfg.stt_model, "response_format": "json"}
        if self._cfg.language and self._cfg.language != "auto":
            data["language"] = self._cfg.language
        if prompt := self._prompt():
            data["prompt"] = prompt
        try:
            with self._lock:  # one request at a time: live previews, dictations and meeting chunks share the model
                resp = self._http.post("/audio/transcriptions", data=data,
                                       files={"file": ("speech.wav", wav, "audio/wav")})
        except httpx.HTTPError as exc:
            raise SpeechError(f"Could not reach Lemonade at {self._cfg.server}: {exc}") from exc
        if resp.status_code != 200:
            raise SpeechError(f"Lemonade returned {resp.status_code}: {resp.text[:300]}")
        # Whisper puts each segment on its own line; dictation wants one flowing text.
        return " ".join((resp.json().get("text") or "").split())

    def transcribe(self, samples: np.ndarray) -> str:
        return self.transcribe_wav(to_wav(samples))

    def warm_up(self) -> None:
        """Load the model now so the first real dictation is not slow."""
        started = time.monotonic()
        self.transcribe(np.zeros(SAMPLE_RATE // 2, dtype=np.int16))
        log.info("Speech model ready in %.1fs", time.monotonic() - started)
