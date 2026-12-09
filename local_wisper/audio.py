"""Microphone capture as 16 kHz mono PCM, which is what Whisper wants."""

from __future__ import annotations

import collections
import io
import threading
import wave

import numpy as np
import sounddevice as sd

SAMPLE_RATE = 16000
_BLOCK = 800  # 50 ms
_PREROLL_BLOCKS = 6  # 300 ms kept from before the hotkey when the mic stays open


class Recorder:
    def __init__(self, keep_open: bool = False) -> None:
        self._keep_open = keep_open
        self._lock = threading.Lock()
        self._frames: list[np.ndarray] = []
        self._preroll: collections.deque[np.ndarray] = collections.deque(maxlen=_PREROLL_BLOCKS)
        self._recording = False
        self.level = 0.0  # peak of the latest 50 ms block, 0..1 (drives the overlay bars)
        self._stream: sd.InputStream | None = None
        if keep_open:
            self._open()

    def _open(self) -> None:
        self._stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                      blocksize=_BLOCK, callback=self._callback)
        self._stream.start()

    def _callback(self, indata, frames, time_info, status) -> None:
        self.level = float(np.abs(indata.astype(np.int32)).max()) / 32768.0
        with self._lock:
            if self._recording:
                self._frames.append(indata.copy())
            else:
                self._preroll.append(indata.copy())

    def start(self) -> None:
        with self._lock:
            self._frames = list(self._preroll)
            self._preroll.clear()
            self._recording = True
        if self._stream is None:
            self._open()

    def snapshot(self) -> np.ndarray:
        """What has been recorded so far, without stopping."""
        with self._lock:
            frames = list(self._frames)
        if not frames:
            return np.zeros(0, dtype=np.int16)
        return np.concatenate(frames).reshape(-1)

    def stop(self) -> np.ndarray:
        """Stop and return the recording as a 1-D int16 array."""
        with self._lock:
            self._recording = False
            self.level = 0.0
            frames, self._frames = self._frames, []
        if not self._keep_open and self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        if not frames:
            return np.zeros(0, dtype=np.int16)
        return np.concatenate(frames).reshape(-1)

    def close(self) -> None:
        if self._stream is not None:
            self._stream.close()
            self._stream = None


def to_wav(samples: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(samples.astype(np.int16).tobytes())
    return buf.getvalue()


def is_silent(samples: np.ndarray) -> bool:
    """True when nothing louder than faint room noise was captured."""
    return samples.size == 0 or int(np.abs(samples.astype(np.int32)).max()) < 400
