"""Short, soft sounds for what the pill shows, so you do not have to look at it.

They are generated once and kept as WAV files, because Windows only plays a sound in the
background from a file.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
import wave
import winsound
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

_RATE = 48000
_VERSION = 1  # raise after changing a sound, so the old files are not used any more
_FADE_IN, _FADE_OUT = 0.006, 0.012  # seconds; without them a note starts and ends with a click

# Notes per sound: (frequency in Hz, start in ms, length in ms, loudness 0..1)
_NOTES = {
    "start": ((659.3, 0, 90, 0.10), (987.8, 50, 95, 0.10)),
    "stop": ((987.8, 0, 80, 0.08), (659.3, 45, 90, 0.08)),
    "lock": ((987.8, 0, 60, 0.09), (1318.5, 55, 90, 0.09)),
    "done": ((1318.5, 0, 110, 0.06),),
    "nothing": ((440.0, 0, 120, 0.07),),
    "error": ((392.0, 0, 110, 0.10), (311.1, 85, 150, 0.10)),
    "offer": ((784.0, 0, 120, 0.07), (1174.7, 90, 170, 0.07)),
}
NAMES = tuple(_NOTES)
_lock = threading.Lock()


def play(name: str, folder: Path | None = None) -> None:
    """Start a sound and return at once. `folder` is where the files are kept (default: the temp folder).

    A sound is never worth an error: if it cannot be played, that is only noted in the log.
    """
    try:
        winsound.PlaySound(str(_file(name, folder)),
                           winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
    except Exception:
        log.debug("Could not play the %s sound", name, exc_info=True)


def prepare(folder: Path | None = None) -> None:
    """Write all files ahead of time, so the first sound is not late."""
    try:
        for name in NAMES:
            _file(name, folder)
    except Exception:
        log.debug("Could not prepare the sounds", exc_info=True)


def _file(name: str, folder: Path | None) -> Path:
    folder = Path(folder) if folder else Path(tempfile.gettempdir()) / "local-wisper-sounds"
    path = folder / f"{name}-{_VERSION}.wav"
    with _lock:
        if not path.exists():
            data = (_samples(name) * 32767).astype("<i2").tobytes()
            folder.mkdir(parents=True, exist_ok=True)
            unfinished = path.with_suffix(".tmp")
            with wave.open(str(unfinished), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(_RATE)
                out.writeframes(data)
            os.replace(unfinished, path)  # never leaves half a file behind to be played later
    return path


def _samples(name: str) -> np.ndarray:
    notes = _NOTES[name]
    out = np.zeros(int(_RATE * max(start + length for _, start, length, _ in notes) / 1000))
    for frequency, start, length, loudness in notes:
        t = np.arange(int(_RATE * length / 1000)) / _RATE
        # A sine with a touch of overtone that dies out first, like a softly struck bell.
        tone = np.sin(2 * np.pi * frequency * t) + 0.18 * np.sin(4 * np.pi * frequency * t) * np.exp(-60 * t)
        fade_in = np.sin(np.minimum(1, t / _FADE_IN) * np.pi / 2) ** 2
        fade_out = np.sin(np.minimum(1, (t[-1] - t) / _FADE_OUT) * np.pi / 2) ** 2
        tone *= fade_in * fade_out * np.exp(-t * 4500 / length)
        begin = int(_RATE * start / 1000)
        out[begin:begin + len(t)] += tone / np.abs(tone).max() * loudness
    return out
