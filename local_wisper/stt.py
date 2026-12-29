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
from typing import Callable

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


class NotAnswering(SpeechError):
    """`gone`: nobody was there or the connection broke, so starting the engine and asking again may help.
    Not so after waiting for an engine that hangs."""

    def __init__(self, detail: str, gone: bool = True) -> None:
        super().__init__(NOT_ANSWERING, detail)
        self.gone = gone


class HebrewLate(NotAnswering):
    """Hebrew was heard, but its model needed too long. What the stock model wrote may be wrong."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail, gone=False)


class GaveWay(Exception):
    """Something else needs the speech engine first. Not a SpeechError: nothing is wrong, so nothing else is tried."""


class Closing(SpeechError):
    """The app is quitting, so the engine is not started any more."""


CONNECT_SECONDS = 0.5  # a running local server accepts within 0.02 s; Windows takes 2 s to say that nobody is there
CONNECT_PATIENTLY = 2.0  # where a failure would lose what was said
DICTATION_SECONDS = 30.0  # for all of it, plus the length of the recording; then the recording is kept to try again
RETRY_SECONDS = 90.0  # the same when the user presses Retry: for models that are healthy, but slow
MEETING_SECONDS = 180.0
MEETING_START_AGAIN = 60.0  # so that every chunk does not wait for an engine that will not start
LOAD_SECONDS = 20.0  # that loading the model in the background may keep a dictation waiting
ENDED_SECONDS = 10.0  # that another copy gets to answer, after the one this app started has ended by itself
WATCH_SECONDS = 20.0
MOST_WATCH_SECONDS = 300.0  # the watch waits twice as long after every failure, up to this; the hotkey always tries

# What Whisper writes for a cough, a click or an empty room. Dropped only when hardly any sound was
# heard, because people do dictate "thank you".
_PHANTOMS = {"thank you", "thanks", "thank you very much", "thanks for watching", "you", "bye", "okay", "ok"}


def dictation_deadline(samples: np.ndarray, retried: bool = False) -> float:
    return time.monotonic() + (RETRY_SECONDS if retried else DICTATION_SECONDS) + samples.size / SAMPLE_RATE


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
        self._http = self._client()
        self._start_lock = threading.Lock()  # held while starting the server and waiting for it
        self._start_failed_at = float("-inf")  # for those who were waiting for that same start
        self._process: subprocess.Popen | None = None  # the server, if this app started it
        self._launch_lock = threading.Lock()  # so that nothing is launched once stop_background() returned
        self._closing = threading.Event()
        self._wake_lock = threading.Lock()  # held while wake() looks, starts and loads
        self._to_load = False  # the server was gone, and the model has not answered since
        self._failures = 0  # to start, load or survive a request, since speech was last transcribed
        self._watch_again_at = float("-inf")
        self._meeting_again_at = float("-inf")  # until then a meeting does not start the server
        self._prompt_cache: tuple[float, str] = (-1.0, "")

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=self._cfg.server.replace("//localhost", "//127.0.0.1"),
                            timeout=httpx.Timeout(MEETING_SECONDS, connect=CONNECT_SECONDS))

    def is_up(self) -> bool:
        try:
            return self._http.get("/health", timeout=httpx.Timeout(1.0, connect=CONNECT_SECONDS)).status_code == 200
        except httpx.HTTPError:
            return False

    def ensure_server(self, wait: float = 40.0, background: bool = False) -> None:
        """Start Lemonade if it is not running, then wait until it answers, for `wait` seconds in all. Callers at
        the same time share one start. `background`: nobody's words depend on it, so give up as soon as the app
        is quitting."""
        asked = time.monotonic()  # before looking: a start may fail meanwhile
        if self.is_up():
            return
        if not self._start_lock.acquire(timeout=max(0.0, asked + wait - time.monotonic())):
            raise NotAnswering("Lemonade is still being started", gone=False)
        try:
            if self._start_failed_at > asked:
                raise NotAnswering("Lemonade did not start in time", gone=False)
            try:
                self._start_server(asked + wait, background)
            except Closing:
                raise
            except Exception:
                self._start_failed_at = time.monotonic()
                self._failed()
                raise
        finally:
            self._start_lock.release()

    def _start_server(self, deadline: float, background: bool) -> None:
        process = None  # the one being waited for, if this app started it
        if self._listening():
            log.info("Lemonade is running; waiting for its answer")  # just started by another caller, or busy
        elif self._process is not None and self._process.poll() is None:
            log.info("Lemonade is still starting; waiting for it")
            process = self._process
        else:
            if not _SERVER_EXE.exists():
                raise SpeechError("Speech engine isn't installed", f"Lemonade was not found at {_SERVER_EXE}")
            with self._launch_lock:
                if background and self._closing.is_set():
                    raise Closing(NOT_ANSWERING, "Quitting; Lemonade is not started")
                log.info("Starting Lemonade Server")
                self._to_load = True
                # If a copy that somebody else started is not answering yet, this one ends by itself at once.
                self._process = process = subprocess.Popen(
                    [str(_SERVER_EXE), "--silent"], close_fds=True,
                    creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW)
        ended_at = None
        while time.monotonic() < deadline:
            if self.is_up():
                return
            if background and self._closing.is_set():
                raise Closing(NOT_ANSWERING, "Quitting; not waiting for Lemonade")
            if process is not None and (code := process.poll()):
                raise NotAnswering(f"Lemonade ended with code {code} while starting", gone=False)
            if process is not None and code == 0:  # another copy was there first, and may still be starting
                ended_at = ended_at or time.monotonic()
                if time.monotonic() - ended_at > ENDED_SECONDS and not self._listening():
                    raise NotAnswering("Lemonade ended while starting, and no other copy answers", gone=False)
            time.sleep(0.1)
        raise NotAnswering("Lemonade did not start in time", gone=False)

    def _failed(self) -> None:
        self._failures += 1
        self._watch_again_at = time.monotonic() + min(MOST_WATCH_SECONDS, WATCH_SECONDS * 2 ** min(self._failures, 10))

    def _listening(self) -> bool:
        """Whether anything accepts connections. Unlike is_up() it does not count a busy server as gone."""
        url = self._http.base_url
        port = url.port or (443 if url.scheme == "https" else 80)
        try:
            socket.create_connection((url.host, port), timeout=CONNECT_SECONDS).close()
        except OSError:
            return False
        return True

    def _load(self) -> None:
        try:
            self.warm_up(LOAD_SECONDS)
        except SpeechError:
            self._failed()
            raise

    def prepare(self) -> None:
        """When the app starts: start the server and load the models. Raises what the user should know. Dictation
        does not wait for this, and a model that takes long is left to load; watch() looks after it."""
        with self._wake_lock:
            self.ensure_server(background=True)
            try:
                self._load()
            except NotAnswering as exc:
                if exc.gone:
                    raise
                log.warning("The speech model is still loading: %s", exc.detail)

    def wake(self) -> None:
        """If Lemonade is gone, start it and load the model, in the background. Called when a recording starts,
        so that this happens while the user talks. Returns at once."""
        threading.Thread(target=self._wake, name="speech engine", daemon=True).start()

    def _wake(self) -> None:
        if self._closing.is_set() or not self._wake_lock.acquire(blocking=False):
            return
        try:
            if not self._listening():
                log.warning("The speech engine has stopped")
                self.ensure_server(background=True)
            elif not self._to_load:
                return
            if not self._closing.is_set():
                self._load()
        except Closing as exc:
            log.info("%s", exc.detail)
        except SpeechError as exc:
            log.warning("Speech engine: %s", exc.detail)
        except Exception:
            log.exception("Could not start the speech engine")
        finally:
            self._wake_lock.release()

    def watch(self) -> None:
        """Until stop_background(): notice a Lemonade that has stopped before the next dictation needs it."""
        while not self._closing.wait(WATCH_SECONDS):
            if time.monotonic() >= self._watch_again_at:
                self._wake()

    def stop_background(self) -> None:
        """On quit: from now on Lemonade is only started for a recording that still has to be transcribed."""
        with self._launch_lock:
            self._closing.set()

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

    def _post(self, seconds: float, connect: float, give_way: Callable[[], bool] | None = None,
              **request) -> httpx.Response:
        """httpx only limits the wait for the next byte, so the limit for the whole answer needs a thread. One that
        is given up on ends when the server answers or goes quiet. With `give_way` the connection is closed then, so
        that the server can stop too."""
        http = self._client() if give_way else self._http
        result: list[httpx.Response | Exception] = []
        given_up = threading.Event()

        def step(name: str, _info: dict) -> None:
            """httpx tells every step. Closing the client does not stop a request that is still connecting."""
            if ".send_request" in name and (given_up.is_set() or give_way()):
                raise GaveWay

        def run() -> None:
            try:
                result.append(http.post("/audio/transcriptions", timeout=httpx.Timeout(seconds, connect=connect),
                                        **({"extensions": {"trace": step}} if give_way else {}), **request))
            except Exception as exc:
                result.append(exc)

        thread = threading.Thread(target=run, name="speech request", daemon=True)
        thread.start()
        if give_way:
            end = time.monotonic() + seconds
            try:
                while thread.is_alive() and time.monotonic() < end:
                    if give_way():
                        raise GaveWay
                    thread.join(0.05)
            finally:
                given_up.set()
                http.close()
        else:
            thread.join(seconds)
        if not result:
            raise httpx.ReadTimeout(f"no complete answer in {seconds:.0f} s")
        if isinstance(result[0], Exception):
            raise result[0]
        return result[0]

    def _request(self, wav: bytes, model: str, language: str, verbose: bool = False, deadline: float | None = None,
                 connect: float = CONNECT_SECONDS, loading: bool = False,
                 give_way: Callable[[], bool] | None = None) -> dict:
        """One transcription request. `verbose` adds the detected language (never send it to
        an NPU model: verbose_json crashes the NPU whisper-server). `deadline` is for everything: waiting for its
        turn and for the whole answer. `loading`: only silence, which says little about whether speech works.
        GaveWay as soon as `give_way()` is true, so that others do not wait behind this request."""
        if deadline is None:
            deadline = time.monotonic() + MEETING_SECONDS
        data = {"model": model, "response_format": "verbose_json" if verbose else "json"}
        if language and language != "auto":
            data["language"] = language
        if prompt := self._prompt():
            data["prompt"] = prompt
        lock = self._lock_for(model)
        if not lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise NotAnswering("Lemonade is still busy with an earlier request", gone=False)
        try:
            if give_way and give_way():  # it began while this was waiting
                raise GaveWay
            if (seconds := deadline - time.monotonic()) <= 0:
                raise NotAnswering("No time is left for another request", gone=False)
            resp = self._post(seconds, connect, give_way, data=data, files={"file": ("speech.wav", wav, "audio/wav")})
        except httpx.HTTPError as exc:
            hangs = isinstance(exc, httpx.TimeoutException) and not isinstance(exc, httpx.ConnectTimeout)
            if not loading and not hangs and not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                self._failed()  # it was there, and is not any more
            raise NotAnswering(f"Could not reach Lemonade: {exc!r}", gone=not hangs) from exc
        finally:
            lock.release()
        if resp.status_code != 200:
            raise SpeechError("Speech engine had a problem", f"Lemonade returned {resp.status_code}: {resp.text[:300]}")
        try:
            body = resp.json()
            text = (body["text"] or "").replace("\n", "")
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SpeechError("Speech engine had a problem", f"Unexpected answer: {resp.text[:300]}") from exc
        # Whisper ends each segment with a newline, and segments can break inside a word
        # ("C\nuisines"); every new word already starts with a space, so just drop them.
        body["text"] = " ".join(text.split())
        if model == self._cfg.stt_model:
            self._to_load = False
        if not loading:
            self._failures, self._watch_again_at, self._meeting_again_at = 0, float("-inf"), float("-inf")
        return body

    def _is_hebrew(self, body: dict) -> bool:
        detected = str(body.get("detected_language") or body.get("language") or "").lower()
        probs = body.get("language_probabilities") or {}
        return detected in _HEBREW_LIKE or (isinstance(probs, dict) and probs.get("he", 0) >= 0.3)

    def transcribe_wav(self, wav: bytes, language: str | None = None, dictated: np.ndarray | None = None,
                       hebrew_late: bool = False, **limits) -> str:
        """Transcribe with the dictation model. With a Hebrew model configured, recordings
        detected as Hebrew are transcribed again by it (English stays on the stock model,
        which is far better at English). With a fixed language there is one pass and no guessing:
        less than half the time. `dictated`: the sound, if the user can try it again. Then a Hebrew model that
        only needs longer is an error (HebrewLate), because what the stock model heard may be wrong, and with
        `hebrew_late`, for a recording where that happened before, so is any other failure of it. A meeting chunk
        keeps those words. `limits`: `deadline`, `connect` and `give_way`, as for _request."""
        language = language or self._cfg.language
        hebrew = self._cfg.hebrew_model
        if hebrew and language == "he":
            return self._request(wav, hebrew, "he", **limits)["text"]
        if not hebrew or language != "auto":
            return self._request(wav, self._cfg.stt_model, language, **limits)["text"]
        first = self._request(wav, self._cfg.stt_model, "auto", verbose=True, **limits)
        if not self._is_hebrew(first):
            return first["text"]
        try:
            return self._request(wav, hebrew, "he", **limits)["text"]
        except SpeechError as exc:
            if dictated is not None and isinstance(exc, NotAnswering) and not exc.gone:
                raise HebrewLate(exc.detail) from exc
            kept = first["text"] if dictated is None else drop_phantom(first["text"], dictated)
            if hebrew_late or not re.search(r"\w", kept):
                raise  # never end with nothing: Hebrew was heard
            log.warning("Hebrew model failed, keeping the stock transcript: %s", exc.detail)
            return first["text"]

    def transcribe(self, samples: np.ndarray, connect: float = CONNECT_SECONDS, deadline: float | None = None,
                   hebrew_late: bool = False) -> str:
        text = self.transcribe_wav(to_wav(samples), dictated=samples, hebrew_late=hebrew_late, connect=connect,
                                   deadline=deadline or dictation_deadline(samples))
        return drop_phantom(text, samples)

    def transcribe_final(self, samples: np.ndarray, deadline: float | None = None, hebrew_late: bool = False) -> str:
        """Like transcribe, but if the speech engine is down or restarting, start it and try again. All of it
        ends at the deadline."""
        deadline = deadline or dictation_deadline(samples)
        try:
            return self.transcribe(samples, deadline=deadline, hebrew_late=hebrew_late)
        except SpeechError as exc:
            if isinstance(exc, NotAnswering) and not exc.gone:
                raise  # it hangs: waiting as long again would not help, and the recording is kept
            log.warning("Transcription failed, trying once more: %s", exc.detail)
        time.sleep(0.5)  # Lemonade restarts a crashed model by itself
        self.ensure_server(min(40.0, deadline - time.monotonic()))
        return self.transcribe(samples, CONNECT_PATIENTLY, deadline, hebrew_late)

    def transcribe_meeting(self, samples: np.ndarray, give_way: Callable[[], bool] | None = None) -> str:
        """Transcribe a meeting chunk. On the NPU engine the language must be fixed (detecting
        it there doubles the time); Hebrew always goes to the Hebrew model on the GPU, which the
        NPU cannot run. Falls back to the GPU if the NPU model fails (another app can take the NPU).
        A chunk that fails is missing in the meeting, so if the engine is gone it is started and asked once more. An engine that does
        not survive this either is then left alone for a while. `give_way`: as for _request."""
        try:
            return self._transcribe_meeting(samples, give_way)
        except NotAnswering as exc:
            if not exc.gone or time.monotonic() < self._meeting_again_at:
                raise
            log.warning("Meeting chunk failed, trying once more: %s", exc.detail)
        try:
            self.ensure_server(background=give_way is not None)  # after Quit not for a piece whose sound is kept
            return self._transcribe_meeting(samples, give_way)
        except NotAnswering:
            self._meeting_again_at = time.monotonic() + MEETING_START_AGAIN
            raise

    def _transcribe_meeting(self, samples: np.ndarray, give_way: Callable[[], bool] | None) -> str:
        cfg = self._cfg
        language = cfg.meeting_language or cfg.language
        wav = to_wav(samples)
        if cfg.meeting_engine == "npu" and not (language == "he" and cfg.hebrew_model):
            try:
                return self._request(wav, cfg.npu_model, "en" if language == "auto" else language,
                                     connect=CONNECT_PATIENTLY, give_way=give_way)["text"]
            except SpeechError as exc:
                log.warning("NPU transcription failed, using the GPU for this chunk: %s", exc.detail)
        return self.transcribe_wav(wav, language=language, connect=CONNECT_PATIENTLY, give_way=give_way)

    def warm_up(self, seconds: float = MEETING_SECONDS) -> None:
        """Load the model now so the first real dictation is not slow."""
        started = time.monotonic()
        self._to_load = True  # until it answers
        silence = to_wav(np.zeros(SAMPLE_RATE // 2, dtype=np.int16))
        self._request(silence, self._cfg.stt_model, "en", deadline=started + seconds, loading=True)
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
                    self._request(silence, model, language, deadline=time.monotonic() + seconds, loading=True)
                except SpeechError as exc:
                    if isinstance(exc, NotAnswering) and exc.gone:
                        raise  # it took the whole server with it
                    log.warning("Could not load %s: %s", model, exc.detail)
        self._watch_again_at = float("-inf")
