"""Failed pieces of meetings: sound that the speech engine could not write down. Each waits as a sound file on this
computer until it has been written down after all, and is deleted then.

The name of a file says when the piece began, which side it is and which meeting it belongs to, so there is no list
that could disagree with the files. The transcript has a line with the same code where the piece is missing. Beside a
sound there can be a .tmp file (not completely saved)."""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import re
import struct
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

import numpy as np

from . import old_data
from .audio import SAMPLE_RATE, to_wav
from .config import DATA_DIR

log = logging.getLogger(__name__)

FOLDER = DATA_DIR / "unfinished-meetings"  # not in "unfinished": those are pasted where the cursor is
CODE = r"[0-9]{8}-[0-9]{6}-[0-9]{6}-(?:me|others)"
_NAME = re.compile(rf"({CODE}) (.+)\.wav")
# Of all files that the app makes there: the second meeting of a minute has the number 2.
NAME = re.compile(rf"{CODE} ([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}} [0-9]{{4}})(?: \((?:[2-9]|[1-9][0-9]+)\))?"
                  r" meeting\.md\.(?:wav|tmp)")
_EMPTY = to_wav(np.zeros(0, dtype=np.int16))  # what every sound file begins with, but for the two sizes in it


class Piece(NamedTuple):
    code: str  # when it began (local time, to the microsecond) and its side: no two are the same
    meeting: str  # id of its meeting when it was saved
    path: Path

    @property
    def clock(self) -> str:
        """When it began, as the transcript writes it."""
        return ":".join(re.findall("..", self.code[9:15]))


def is_ours(name: str) -> bool:
    """Whether the app can have given a file this name: both dates in it exist."""
    match = NAME.fullmatch(name)
    return bool(match) and old_data.name_date(name) is not None and old_data.date_in(match[1], "%Y-%m-%d %H%M") is not None


def code_for(began: float, side: str) -> str:
    """`began` is by the PC's clock (seconds since 1970)."""
    while True:
        code = f"{datetime.fromtimestamp(began):%Y%m%d-%H%M%S-%f}-{side.lower()}"
        if not any(FOLDER.glob(f"{code} *")):  # it can be there only if the clock was put back
            return code
        began += 1e-6


def save(samples: np.ndarray, code: str, meeting: str) -> None:
    """All of it or nothing, also if the power goes."""
    FOLDER.mkdir(parents=True, exist_ok=True)
    path = FOLDER / f"{code} {meeting}.wav"
    partial = path.with_suffix(".tmp")
    try:
        with partial.open("wb") as file:
            file.write(to_wav(samples))
            file.flush()
            os.fsync(file.fileno())
        _patiently(lambda: partial.replace(path))
    except OSError:
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)
        raise


def _patiently(change) -> None:
    """A virus scanner or a back-up can have a file open for a moment."""
    for attempt in range(10):
        try:
            return change()
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.1)


def kept() -> list[Piece]:
    """All sounds there are, oldest first. Damaged files are left out. OSError if the folder can't be read: then nothing is
    known, which is not the same as nothing being there."""
    try:
        with os.scandir(FOLDER) as entries:
            files = [(entry, match) for entry in entries if (match := _NAME.fullmatch(entry.name))]
        return sorted(Piece(match[1], match[2], Path(entry.path)) for entry, match in files if _is_whole(entry))
    except FileNotFoundError:
        return []


def _is_whole(entry: os.DirEntry) -> bool:
    try:
        stat = entry.stat()
        return _has_all_sound(entry.path, stat.st_size, stat.st_mtime_ns)
    except FileNotFoundError:
        return False
    except OSError:  # in use just now, so not known to be damaged
        return True


@functools.lru_cache(maxsize=4096)  # the window asks every second
def _has_all_sound(path: str, size: int, _changed: int) -> bool:
    with open(path, "rb") as file:
        head = file.read(len(_EMPTY))
    sound = size - len(_EMPTY)
    return sound > 0 and head == _EMPTY[:4] + struct.pack("<I", size - 8) + _EMPTY[8:-4] + struct.pack("<I", sound)


def sound(piece: Piece) -> np.ndarray:
    with wave.open(str(piece.path)) as wav:
        return np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)


def forget(piece: Piece) -> None:
    """Its words are in the transcript. If another program has the sound open, this is done again later."""
    try:
        _patiently(lambda: piece.path.unlink(missing_ok=True))
    except OSError:
        log.warning("Could not delete a piece of a meeting", exc_info=True)


def sweep() -> None:
    """When the app starts: what a crash left behind. A sound that was saved but for its name gets that, and half a
    sound is deleted: the transcript says that it is lost."""
    try:
        for partial in FOLDER.glob("*.tmp"):
            if not is_ours(partial.name):
                continue
            try:
                stat = partial.stat()
                if _NAME.fullmatch(f"{partial.stem}.wav") and _has_all_sound(str(partial), stat.st_size, stat.st_mtime_ns):
                    partial.replace(partial.with_suffix(".wav"))
                else:
                    partial.unlink()
            except OSError:
                log.warning("Could not clear up after a failed piece of a meeting", exc_info=True)
    except OSError:
        log.exception("Could not clear up the failed pieces of meetings")
