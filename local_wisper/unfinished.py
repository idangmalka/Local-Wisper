"""Failed recordings: dictations and requests that could not be finished. Each waits as a sound file on this computer
from the moment it fails until its text has arrived or it is forgotten, and is deleted then.

The name of a file says when the recording was made and whether it was a request, so there is no list that could
disagree with the files. Older versions read and write the same .wav files: keep the name and the format. Beside one
there can be a .tmp file (not completely saved) and a .gone file (to be deleted, but still in use by another program)."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Callable

import numpy as np

from . import old_data
from .audio import SAMPLE_RATE, is_silent, to_wav
from .config import DATA_DIR

log = logging.getLogger(__name__)

FOLDER = DATA_DIR / "unfinished"
NAME = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{6}-(?:ask|dictate)\.(?:wav|tmp|gone)")  # of all files that the app makes there


def file_for(ask: bool, made_at: float) -> Path:
    """`made_at` (seconds since 1970, when the recording was made) keeps them in order."""
    return FOLDER / f"{datetime.fromtimestamp(made_at):%Y%m%d-%H%M%S-%f}-{'ask' if ask else 'dictate'}.wav"


def save(samples: np.ndarray, ask: bool, made_at: float) -> Path:
    """If this fails, part of the sound can be on disk all the same: forget() deletes that too."""
    FOLDER.mkdir(parents=True, exist_ok=True)
    path = file_for(ask, made_at)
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
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)
        raise
    return path


def load() -> list[tuple[Path, np.ndarray, bool, float]]:
    """(file, samples, whether it was a request, when it was made), oldest first."""
    for marker in FOLDER.glob("*.gone"):
        if _is_ours(marker):
            forget_when_free(marker.with_suffix(".wav"))
    _recover()
    found = []
    for path in sorted(FOLDER.glob("*.wav")):
        if path.with_suffix(".gone").exists():
            continue
        try:
            made_at, samples = _made_at(path), _read(path)
        except Exception:  # damaged files raise many kinds, and none may stop the app from starting
            log.warning("Could not read a failed recording", exc_info=True)
            continue
        found.append((path, samples, path.stem.endswith("-ask"), made_at))
    return found


def _recover() -> None:
    """A crash while saving leaves a .tmp file: use the sound that is in it."""
    for partial in FOLDER.glob("*.tmp"):
        if not _is_ours(partial) or partial.with_suffix(".gone").exists():
            continue
        try:
            path = partial.rename(partial.with_suffix(".wav"))  # Windows refuses this while it is still being written
        except OSError:
            continue
        try:
            empty = is_silent(_read(path))
            size = path.stat().st_size
            if size % 2:  # it ends half way a sample, which older versions refuse to read
                os.truncate(path, size - 1)
        except (EOFError, ValueError, wave.Error):
            empty = True
        except Exception:
            log.warning("Could not recover a failed recording", exc_info=True)
            continue
        if empty:
            forget_when_free(path)


def _is_ours(path: Path) -> bool:
    return bool(NAME.fullmatch(path.name)) and old_data.name_date(path.name) is not None


def _made_at(path: Path) -> float:
    return datetime.strptime(path.stem.rsplit("-", 1)[0], "%Y%m%d-%H%M%S-%f").timestamp()


def _read(path: Path) -> np.ndarray:
    with wave.open(str(path)) as wav:
        if wav.getframerate() != SAMPLE_RATE:
            raise ValueError("not a recording of this app")
        sound = wav.readframes(wav.getnframes())
    return np.frombuffer(sound[:len(sound) // 2 * 2], dtype=np.int16)  # a cut-off file can end half way a sample


def forget(path: Path, wait: float = 0.0, stop: Callable[[], bool] = lambda: False) -> bool:
    """Delete all there is of it, the marker last. False if that is not possible within `wait` seconds, mostly because
    another program has it open, or if stop() says so before all is gone."""
    deadline = time.monotonic() + wait
    while True:
        try:
            for suffix in (".tmp", ".wav", ".gone"):
                if stop():
                    return False
                path.with_suffix(suffix).unlink(missing_ok=True)
            return True
        except OSError:
            if time.monotonic() >= deadline:
                log.warning("Could not delete a failed recording", exc_info=True)
                return False
        time.sleep(0.05)


def forget_when_free(path: Path) -> None:
    """Delete it now, or in the background as soon as no other program has it open. A marker beside it makes the next
    start go on with that, instead of offering it again."""
    def keep_trying() -> None:
        while not forget(path, wait=5.0):
            time.sleep(5.0)

    if not forget(path):
        try:
            path.with_suffix(".gone").touch()
        except OSError:
            log.warning("Could not mark a recording as gone", exc_info=True)
        threading.Thread(target=keep_trying, name="forget a recording", daemon=True).start()
