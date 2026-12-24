"""Recordings that could not be written down before the app closed. They wait as sound files on this
computer until they are tried again or forgotten, and are deleted then."""

from __future__ import annotations

import logging
import wave
from datetime import datetime
from pathlib import Path

import numpy as np

from .audio import SAMPLE_RATE, to_wav
from .config import DATA_DIR

log = logging.getLogger(__name__)

FOLDER = DATA_DIR / "unfinished"


def save(samples: np.ndarray, ask: bool, made_at: float) -> Path:
    """`made_at` (seconds since 1970, when the recording was made) keeps them in order."""
    FOLDER.mkdir(parents=True, exist_ok=True)
    path = FOLDER / f"{datetime.fromtimestamp(made_at):%Y%m%d-%H%M%S-%f}-{'ask' if ask else 'dictate'}.wav"
    partial = path.with_suffix(".tmp")
    partial.write_bytes(to_wav(samples))
    partial.replace(path)
    return path


def load() -> list[tuple[Path, np.ndarray, bool, float]]:
    """(file, samples, whether it was a request, when it was made), oldest first."""
    found = []
    for path in sorted(FOLDER.glob("*.wav")):
        try:
            with wave.open(str(path)) as wav:
                if wav.getframerate() != SAMPLE_RATE:
                    continue
                samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)
            made_at = datetime.strptime(path.stem.rsplit("-", 1)[0], "%Y%m%d-%H%M%S-%f").timestamp()
        except (OSError, EOFError, ValueError, wave.Error):
            log.warning("Could not read an unfinished recording", exc_info=True)
            continue
        found.append((path, samples, path.stem.endswith("-ask"), made_at))
    return found


def forget(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("Could not delete an unfinished recording", exc_info=True)
