"""Speech to text through the local Lemonade server (Whisper on the graphics chip)."""

from __future__ import annotations

import logging
import os
import re
import socket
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
    """str() is fit to show the user; `detail` is for the log."""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail or message


NOT_ANSWERING = "Speech engine isn't answering"
CONNECT_SECONDS = 0.5  # a running local server accepts within 0.02 s; Windows takes 2 s to say that nobody is there
WATCH_SECONDS = 20.0
START_AGAIN_SECONDS = 300.0  # after a start that failed, before the watch tries again; the hotkey always does

# What Whisper writes for a cough, a click or an empty room. Dropped only when hardly any sound was
# heard, because people do dictate "thank you".
_PHANTOMS = {"thank you", "thanks", "thank you very much", "thanks for watching", "you", "bye", "okay", "ok"}


def noise_level(peaks: np.ndarray) -> float:
    """The room's noise, from the peaks of 20 ms blocks: the loudest block of the quietest 0.1 s. Every natural
    recording has a moment like that. Zeros at the start are the driver starting up, not the room; later ones
    are a microphone that mutes silence."""
    peaks = peaks[np.argmax(peaks > 0):] if peaks.any() else peaks[:0]
    if peaks.size < 5:
        return 0.0
    return float(np.lib.stride_tricks.sliding_window_view(peaks, 5).max(axis=1).min())


def drop_phantom(text: str, samples: np.ndarray) -> str:
    """"" for text Whisper made up from noise: no letters or digits, or a stock phrase without speech."""
    words = re.sub(r"[^\w\s]", "", text).strip().lower()
    if not words:
        return ""
    if words in _PHANTOMS:
        # A spoken word, however short, fills most of a quarter of a second. Clicks and knocks do not.
        blocks = np.abs(samples[: samples.size // 320 * 320].reshape(-1, 320).astype(np.int32)).max(axis=1)
        if not blocks.size:
            return ""
        loud = blocks > max(600.0, min(3.0 * noise_level(blocks), 1500.0))
        if np.convolve(loud, np.ones(12, dtype=int)).max() < 7:  # of 12 blocks of 20 ms
            return ""
    return text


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
        log.warning("Whisper prompt is full; %d dictionary words left out of it (the clean-up still gets them)", skipped)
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
        # "localhost" tries IPv6 first, which costs 2 s on every attempt while the server is down.
        self._http = httpx.Client(base_url=cfg.server.replace("//localhost", "//127.0.0.1"),
                                  timeout=httpx.Timeout(180.0, connect=CONNECT_SECONDS))
        self._start_lock = threading.Lock()
        self._start_failed_at = float("-inf")
        self._wake_lock = threading.Lock()  # held while wake() looks, starts and loads
        self._prompt_cache: tuple[float, str] = (-1.0, "")

    def is_up(self) -> bool:
        try:
            return self._http.get("/health", timeout=httpx.Timeout(1.0, connect=CONNECT_SECONDS)).status_code == 200
        except httpx.HTTPError:
            return False

    def ensure_server(self, wait: float = 40.0) -> None:
        """Start Lemonade if it is not answering, then wait for it. Callers at the same time share one start."""
        if self.is_up():
            return
        asked = time.monotonic()
        with self._start_lock:
            if self._start_failed_at > asked:
                raise SpeechError(NOT_ANSWERING, "Lemonade did not start in time")
            if not self.is_up():
                try:
                    self._start_server(wait)
                except Exception:
                    self._start_failed_at = time.monotonic()
                    raise

    def _start_server(self, wait: float) -> None:
        if not _SERVER_EXE.exists():
            raise SpeechError("Speech engine isn't installed", f"Lemonade was not found at {_SERVER_EXE}")
        log.info("Starting Lemonade Server")
        subprocess.Popen([str(_SERVER_EXE), "--silent"], creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW,
                         close_fds=True)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if self.is_up():
                return
            time.sleep(0.1)
        raise SpeechError(NOT_ANSWERING, "Lemonade did not start in time")

    def _listening(self) -> bool:
        """Whether anything accepts connections. Unlike is_up() it does not count a busy server as gone."""
        url = self._http.base_url
        try:
            socket.create_connection((url.host, url.port or 80), timeout=CONNECT_SECONDS).close()
        except OSError:
            return False
        return True

    def wake(self) -> None:
        """If Lemonade is gone, start it and load the model, in the background. Called when a recording starts,
        so that this happens while the user talks. Returns at once."""
        threading.Thread(target=self._wake, name="speech engine", daemon=True).start()

    def _wake(self) -> None:
        if not self._wake_lock.acquire(blocking=False):
            return
        try:
            if self._listening():
                return
            log.warning("The speech engine has stopped")
            self.ensure_server()
            self.warm_up()
        except SpeechError as exc:
            log.warning("Speech engine: %s", exc.detail)
        except Exception:
            log.exception("Could not start the speech engine")
        finally:
            self._wake_lock.release()

    def watch(self, stop: threading.Event) -> None:
        """Until `stop`: notice a Lemonade that has stopped before the next dictation needs it."""
        while not stop.wait(WATCH_SECONDS):
            if time.monotonic() - self._start_failed_at > START_AGAIN_SECONDS:
                self._wake()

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
            raise SpeechError(NOT_ANSWERING, f"Could not reach Lemonade: {exc!r}") from exc
        if resp.status_code != 200:
            raise SpeechError("Speech engine had a problem", f"Lemonade returned {resp.status_code}: {resp.text[:300]}")
        body = resp.json()
        # Whisper ends each segment with a newline, and segments can break inside a word
        # ("C\nuisines"); every new word already starts with a space, so just drop them.
        body["text"] = " ".join((body.get("text") or "").replace("\n", "").split())
        return body

    def _is_hebrew(self, body: dict) -> bool:
        detected = str(body.get("detected_language") or body.get("language") or "").lower()
        probs = body.get("language_probabilities") or {}
        return detected in _HEBREW_LIKE or (isinstance(probs, dict) and probs.get("he", 0) >= 0.3)

    def transcribe_wav(self, wav: bytes, language: str | None = None) -> str:
        """Transcribe with the dictation model. With a Hebrew model configured, recordings
        detected as Hebrew are transcribed again by it (English stays on the stock model,
        which is far better at English). With a fixed language there is one pass and no guessing:
        less than half the time."""
        language = language or self._cfg.language
        hebrew = self._cfg.hebrew_model
        if hebrew and language == "he":
            return self._request(wav, hebrew, "he")["text"]
        if not hebrew or language != "auto":
            return self._request(wav, self._cfg.stt_model, language)["text"]
        first = self._request(wav, self._cfg.stt_model, "auto", verbose=True)
        if not self._is_hebrew(first):
            return first["text"]
        try:
            return self._request(wav, hebrew, "he")["text"]
        except SpeechError as exc:
            log.warning("Hebrew model failed, keeping the stock transcript: %s", exc.detail)
            return first["text"]

    def transcribe(self, samples: np.ndarray) -> str:
        return drop_phantom(self.transcribe_wav(to_wav(samples)), samples)

    def transcribe_final(self, samples: np.ndarray) -> str:
        """Like transcribe, but if the speech engine is down or restarting, start it and try again."""
        try:
            return self.transcribe(samples)
        except SpeechError as exc:
            log.warning("Transcription failed, trying once more: %s", exc.detail)
        time.sleep(0.5)  # Lemonade restarts a crashed model by itself
        self.ensure_server()
        return self.transcribe(samples)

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
                log.warning("NPU transcription failed, using the GPU for this chunk: %s", exc.detail)
        return self.transcribe_wav(wav, language=language)

    def warm_up(self) -> None:
        """Load the model now so the first real dictation is not slow."""
        started = time.monotonic()
        silence = to_wav(np.zeros(SAMPLE_RATE // 2, dtype=np.int16))
        self._request(silence, self._cfg.stt_model, "en")
        log.info("Speech model ready in %.1fs", time.monotonic() - started)
        # Also load the other models in use, so their first request is not slow. The Hebrew model takes
        # 1.6 GB of graphics memory, so not when the language settings rule Hebrew out.
        extra = []
        if {self._cfg.language, self._cfg.meeting_language or self._cfg.language} & {"auto", "he"}:
            extra.append((self._cfg.hebrew_model, "he"))
        if self._cfg.meeting_engine == "npu":
            extra.append((self._cfg.npu_model, "en"))
        for model, language in extra:
            if model:
                try:
                    self._request(silence, model, language)
                except SpeechError as exc:
                    log.warning("Could not load %s: %s", model, exc.detail)
