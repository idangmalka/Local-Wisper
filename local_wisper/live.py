"""Transcribes while the user is still talking, so little is left to do when the key is released.

Two savings, both measured to give the same words as one request at the end:
- Whisper always works on a 30 s window, so once a recording passes SPLIT_AFTER it is cut at a pause
  and the finished part is transcribed right away. Only the rest remains at release (0.4 s, not 1.8 s,
  for a minute of speech).
- The live preview sends the same request the final transcription would. If nothing was said after
  the last one, its text is the result.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

import numpy as np

from .audio import SAMPLE_RATE
from .stt import HebrewLate, NotAnswering, SpeechError, Transcriber, dictation_deadline, noise_level

log = logging.getLogger(__name__)

_BLOCK = SAMPLE_RATE // 50  # 20 ms
SPLIT_AFTER = 20 * SAMPLE_RATE  # cutting only this late keeps the text as good as in one piece
_PAUSE_BLOCKS = 20  # 0.4 s of quiet is a safe place to cut
_SETTLED_BLOCKS = 12  # after 0.24 s of quiet the user may be about to let go: transcribe at once
_PREVIEW_GAP = 0.9  # otherwise wait this long between previews, so a release rarely has to queue
_MIN_SPEECH = int(0.5 * SAMPLE_RATE)
_MOST_FAILURES = 3  # the speech engine may be starting again, which takes a second


def _loud_blocks(samples: np.ndarray) -> np.ndarray:
    """For every 20 ms block, whether it may hold speech. Errs towards speech: a quiet last word must never
    be mistaken for silence, however loud the words before it, so what counts is the room's own noise. The
    speaking level only limits that, for recordings without a quiet moment to measure the noise in. In a
    noisy room this finds speech everywhere: then nothing is cut or reused, which only costs time."""
    count = samples.size // _BLOCK
    if not count:
        return np.zeros(0, dtype=bool)
    blocks = samples[:count * _BLOCK].reshape(count, _BLOCK).astype(np.float32)
    peaks = np.abs(blocks).max(axis=1)
    loud = peaks > max(250.0, min(1.7 * noise_level(peaks), 0.04 * float(np.percentile(peaks, 95))))
    # A word hardly louder than the room hides among the peaks, but its energy over 60 ms still stands out.
    energy = (blocks ** 2).mean(axis=1)
    level = np.sqrt(np.convolve(np.pad(energy, 1), np.ones(3) / 3, mode="valid"))
    return loud | (level > max(100.0, min(1.3 * noise_level(level), 0.04 * float(np.percentile(level, 95)))))


def speech_end(samples: np.ndarray) -> int:
    """Sample index just after the last sound that may be speech; 0 if there is none."""
    loud = np.flatnonzero(_loud_blocks(samples))
    return int(loud[-1] + 1) * _BLOCK if loud.size else 0


def cut_point(samples: np.ndarray) -> int:
    """Middle of the last pause that leaves at least half of SPLIT_AFTER before it; 0 if there is none."""
    loud = _loud_blocks(samples)
    run = 0
    for i in range(loud.size - 1, SPLIT_AFTER // 2 // _BLOCK, -1):
        run = 0 if loud[i] else run + 1
        if run == _PAUSE_BLOCKS:
            return (i + _PAUSE_BLOCKS // 2) * _BLOCK
    return 0


class LiveTranscript:
    """One recording. start() when it begins; then finish(samples) for the text, or cancel()."""

    def __init__(self, stt: Transcriber, snapshot: Callable[[], np.ndarray],
                 on_text: Callable[[str], None] | None = None) -> None:
        self._stt, self._snapshot, self._on_text = stt, snapshot, on_text
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._parts: list[str] = []  # text of the finished parts
        self._done = 0  # samples those parts cover
        self._latest = (0, 0, "")  # start and end sample of the newest preview, and its text
        self._hebrew_late = False  # its model needed too long for this recording: never use the stock words
        self.reused = False  # the last preview was the result (for the log)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="live", daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self._stop.set()

    def finish(self, samples: np.ndarray, retried: bool = False) -> str:
        """The whole recording as text. `samples` starts with everything snapshot() returned. One limit holds for
        all of it, a longer one if the user asked for it again; SpeechError after that, and it can be called
        again."""
        deadline = dictation_deadline(samples, retried)
        self._stop.set()
        if self._thread is not None:
            self._thread.join(max(0.0, deadline - time.monotonic()))  # at most one request, often the one needed
            if self._thread.is_alive():
                raise NotAnswering("The last preview never got an answer", gone=False)
        rest = samples[self._done:]
        start, end, text = self._latest
        self.reused = bool(text) and start == self._done and end > start and self._done + speech_end(rest) <= end
        if not self.reused:
            try:
                text = self._stt.transcribe_final(rest, deadline, self._hebrew_late) if speech_end(rest) else ""
            except HebrewLate:
                self._hebrew_late = True
                raise
        return " ".join(part for part in (*self._parts, text) if part)

    def _run(self) -> None:
        next_preview = resume_at = 0.0
        failures = 0
        while not self._stop.wait(0.06):
            if time.monotonic() < resume_at:
                continue
            samples = self._snapshot()
            if self._stop.is_set():  # it may already be the next recording's sound
                return
            rest = samples[self._done:]
            spoken = speech_end(rest)
            if spoken < _MIN_SPEECH or self._done + spoken <= self._latest[1]:
                continue  # nothing new was said
            try:
                if rest.size > SPLIT_AFTER and (cut := cut_point(rest)):
                    text = self._stt.transcribe(rest[:cut], hebrew_late=self._hebrew_late)
                    if not text:  # there was sound in it: leave it to the final request, with all the rest
                        log.info("A finished part came back empty; the recording is transcribed at the end")
                        return
                    self._parts.append(text)
                    self._done += cut
                    continue
                settled = rest.size - spoken >= _SETTLED_BLOCKS * _BLOCK
                if not settled and time.monotonic() < next_preview:
                    continue
                text = self._stt.transcribe(rest, hebrew_late=self._hebrew_late)
            except SpeechError as exc:
                self._hebrew_late |= isinstance(exc, HebrewLate)
                failures += 1
                if failures < _MOST_FAILURES:
                    resume_at = time.monotonic() + _PREVIEW_GAP
                    continue
                log.info("Live transcription stopped (%s); the recording is transcribed at the end", exc.detail)
                return
            except Exception:
                log.exception("Live transcription stopped")
                return
            self._latest = (self._done, self._done + rest.size, text)
            next_preview = time.monotonic() + _PREVIEW_GAP
            if self._on_text and not self._stop.is_set():
                self._on_text(" ".join(part for part in (*self._parts, text) if part))
