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

from .audio import SAMPLE_RATE, to_wav
from .config import Config

log = logging.getLogger(__name__)

_SERVER_EXE = Path(os.environ.get("LOCALAPPDATA", "")) / "lemonade_server" / "bin" / "LemonadeServer.exe"


class SpeechError(Exception):
    pass


class Transcriber:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._lock = threading.Lock()
        # First request after a model load can take a while; later ones are fast.
        self._http = httpx.Client(base_url=cfg.server, timeout=httpx.Timeout(180.0, connect=3.0))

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

    def transcribe_wav(self, wav: bytes) -> str:
        data = {"model": self._cfg.stt_model, "response_format": "json"}
        if self._cfg.language and self._cfg.language != "auto":
            data["language"] = self._cfg.language
        if self._cfg.vocabulary:
            data["prompt"] = self._cfg.vocabulary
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
