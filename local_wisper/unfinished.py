"""Failed recordings: dictations and requests that could not be finished. Each waits as a sound file on this computer
from the moment it fails until its text has arrived or it is forgotten, and is deleted then.

The name of a file says when the recording was made and whether it was a request, so there is no list that could
disagree with the files. Older versions read and write the same files: keep the name and the format."""

from __future__ import annotations

import logging
import os
import threading
import time
import wave
from datetime import datetime
from pathlib import Path

import numpy as np

from .audio import SAMPLE_RATE, is_silent, to_wav
from .config import DATA_DIR

log = logging.getLogger(__name__)

FOLDER = DATA_DIR / "unfinished"


def save(samples: np.ndarray, ask: bool, made_at: float) -> Path:
    """`made_at` (seconds since 1970, when the recording was made) keeps them in order."""
    FOLDER.mkdir(parents=True, exist_ok=True)
    path = FOLDER / f"{datetime.fromtimestamp(made_at):%Y%m%d-%H%M%S-%f}-{'ask' if ask else 'dictate'}.wav"
    partial = path.with_suffix(".tmp")
    try:
        with partial.open("wb") as fh:
            fh.write(to_wav(samples))
            fh.flush()
            os.fsync(fh.fileno())  # else a power cut could leave the name without the sound
        partial.replace(path)
    except OSError:
        if path.exists():  # a second app that just started found the .tmp, and gave it its name
            return path
        forget(partial)
        raise
    return path


def load() -> list[tuple[Path, np.ndarray, bool, float]]:
    """(file, samples, whether it was a request, when it was made), oldest first."""
    _recover()
    found = []
    for path in sorted(FOLDER.glob("*.wav")):
        try:
            made_at, samples = _made_at(path), _read(path)
        except (OSError, EOFError, ValueError, wave.Error):
            log.warning("Could not read a failed recording", exc_info=True)
            continue
        found.append((path, samples, path.stem.endswith("-ask"), made_at))
    return found


def _recover() -> None:
    """A crash while saving leaves a .tmp file: use the sound that is in it."""
    for partial in FOLDER.glob("*.tmp"):
        try:
            _made_at(partial)
            path = partial.rename(partial.with_suffix(".wav"))  # Windows refuses this while it is still being written
        except (OSError, ValueError):
            continue
        try:
            empty = is_silent(_read(path))
        except (EOFError, ValueError, wave.Error):
            empty = True
        except OSError:
            continue
        if empty:
            forget(path)


def _made_at(path: Path) -> float:
    return datetime.strptime(path.stem.rsplit("-", 1)[0], "%Y%m%d-%H%M%S-%f").timestamp()


def _read(path: Path) -> np.ndarray:
    with wave.open(str(path)) as wav:
        if wav.getframerate() != SAMPLE_RATE:
            raise ValueError("not a recording of this app")
        sound = wav.readframes(wav.getnframes())
    return np.frombuffer(sound[:len(sound) // 2 * 2], dtype=np.int16)  # a cut-off file can end half way a sample


def forget(path: Path, wait: float = 0.0) -> bool:
    """Delete it. False if that is not possible within `wait` seconds, mostly because another program has it open."""
    deadline = time.monotonic() + wait
    while True:
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            if time.monotonic() >= deadline:
                log.warning("Could not delete a failed recording", exc_info=True)
                return False
        time.sleep(0.05)


def forget_when_free(path: Path) -> None:
    """Delete it now, or in the background as soon as no other program has it open."""
    def keep_trying() -> None:
        while not forget(path, wait=5.0):
            time.sleep(5.0)

    if not forget(path):
        threading.Thread(target=keep_trying, name="forget a recording", daemon=True).start()
