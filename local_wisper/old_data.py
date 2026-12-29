"""Private data that is deleted by itself once it is too old: entries of the history, failed recordings and failed pieces of
meetings. How old something is, is only taken from the date that the app itself wrote in the entry or in the name of the
file. Without such a date, or with one in the future, it is kept."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import math
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from .config import DATA_DIR

log = logging.getLogger(__name__)

LOOK_EVERY = 3600.0  # seconds
CLOCK_FILE = DATA_DIR / "clock.json"  # {"seen": the last date that was believed, "new": a later one that is not yet, or null}
history_lock = threading.Lock()  # held while an entry is added, and for the moment in which the new history replaces the old
_DAY = 86400.0
KEEP = 91 * _DAY  # 90 days, and one more: what the app wrote has no time zone, and an hour comes twice in autumn
_AHEAD = 3 * _DAY  # a clock that is further ahead than this since the app last ran is not believed at once
_PROOF = 30 * _DAY  # it is, if at least a day later, and within this time, it still goes on from there
_SLACK = 600.0  # seconds that the PC's clock may gain on the time that really went by while the app runs
_NAME_DATE = re.compile(r"\d{8}-\d{6}-\d{6}(?=-)")


class Clock:
    """Says what is too old, but only if the PC's clock can be believed. While the app runs that is held against the
    time that really went by, sleep included."""

    def __init__(self) -> None:
        self._seen: float | None = None  # the last date that was believed (seconds since 1970)...
        self._seen_at: float | None = None  # ...and when that was, by time.monotonic(). None: before this run
        self._new: float | None = None  # a later date that is not believed yet...
        self._new_at = 0.0  # ...and since when

    def limit(self, history: Path) -> float | None:
        """What was made before this moment (seconds since 1970) is too old. None if the clock may be wrong: then nothing
        may be deleted now. OSError if that can't be found out."""
        now, running = time.time(), time.monotonic()
        if self._seen is None:
            self._seen, self._new = _read_clock(history, now)
            if self._new is not None:
                self._new_at = running - (now - self._new)
        ahead = now - self._seen
        jumped = ahead > _AHEAD if self._seen_at is None else ahead - (running - self._seen_at) > _SLACK
        if jumped and not self._goes_on(now, running):
            _write_clock(self._seen, self._new)
            return None
        self._seen, self._seen_at, self._new = now, running, None
        return now - KEEP if _write_clock(now, None) else None  # else the next start would go by an old date

    def _goes_on(self, now: float, running: float) -> bool:
        """Whether the new date went on for a day like the time did. If not like the time, the day begins again."""
        waited = running - self._new_at
        if self._new is None or not 0 <= waited <= _PROOF or abs(now - self._new - waited) > _SLACK:
            self._new, self._new_at, waited = now, running, 0.0
            log.info("The date is much later than it was: nothing old is deleted until it has been so for a day")
        return waited >= _DAY


def _read_clock(history: Path, now: float) -> tuple[float, float | None]:
    try:
        content = CLOCK_FILE.read_bytes()
    except FileNotFoundError:  # the very first look: the app was last used when the newest entry was made
        dates = [made for line in _lines(history) if (made := _entry_date(line)) is not None and made <= now]
        return max(dates, default=0.0), None
    try:
        read = json.loads(content)
        seen, new = read["seen"], read["new"]
        if _is_date(seen) and (new is None or _is_date(new)):
            return seen, new
    except (ValueError, TypeError, KeyError, OverflowError):
        pass
    log.warning("The file about the clock is damaged")
    return 0.0, None


def _is_date(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _write_clock(seen: float, new: float | None) -> bool:
    partial = CLOCK_FILE.with_name(CLOCK_FILE.name + ".tmp")
    try:
        partial.write_text(json.dumps({"seen": seen, "new": new}), encoding="utf-8")
        os.replace(partial, CLOCK_FILE)
        return True
    except OSError:
        log.warning("Could not save the date of this look", exc_info=True)
        return False


# --- failed recordings and pieces ---


def name_date(name: str) -> float | None:
    """When the sound with this name, or code, was made (seconds since 1970). None if the name does not say."""
    found = _NAME_DATE.match(name)
    return _date(found[0], "%Y%m%d-%H%M%S-%f") if found else None


def sound_is_gone(code: str, now: float) -> bool:
    """Whether the sound of the piece with this code would have been deleted by now."""
    made = name_date(code)
    return made is not None and made < now - KEEP


def files(folder: Path, names: re.Pattern, before: float) -> list[Path]:
    """The files in this folder with such a name, made before this moment. OSError if the folder can't be read."""
    try:
        return [path for path in folder.iterdir() if names.fullmatch(path.name)
                and (made := name_date(path.name)) is not None and made < before and path.is_file()]
    except FileNotFoundError:
        return []


def _date(text: str, form: str) -> float | None:
    try:
        return datetime.strptime(text, form).timestamp()
    except (ValueError, OverflowError, OSError):  # Windows can't convert dates before 1970
        return None


# --- history ---


def _lines(history: Path) -> list[bytes]:
    try:
        return list(io.BytesIO(history.read_bytes()))
    except FileNotFoundError:
        return []


def _entry_date(line: bytes) -> float | None:
    try:
        entry = json.loads(line.decode("utf-8"))
        return _date(entry["time"], "%Y-%m-%dT%H:%M:%S")
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def add_entry(history: Path, entry: dict) -> None:
    with history_lock, history.open("a+b") as file:
        end = b""
        if file.seek(0, os.SEEK_END):
            file.seek(-1, os.SEEK_END)
            if file.read(1) != b"\n":  # a crash cut the last line off: this one must not end up in it
                end = os.linesep.encode()
        file.write(end + (json.dumps(entry, ensure_ascii=False) + os.linesep).encode("utf-8"))


def delete_entries(history: Path, before: float) -> int:
    """Delete the entries made before this moment. Returns how many. The other lines stay, letter for letter. The new
    history is written beside the old one, which it replaces at once when it is on the disk: so a crash leaves one of the
    two, whole. Entries can be added meanwhile."""
    partial = history.with_name(history.name + ".tmp")
    partial.unlink(missing_ok=True)  # left by a crash
    old = _lines(history)
    kept = [line for line in old if (made := _entry_date(line)) is None or made >= before]
    if len(kept) == len(old):
        return 0
    known = b"".join(old)
    try:
        _write(partial, "wb", b"".join(kept))
        for _attempt in range(20):
            with history_lock:
                now = history.read_bytes()
                if not now.startswith(known):
                    log.info("The history was changed by another program just now, so its old entries are deleted later")
                    return 0
                if added := now[len(known):]:
                    _write(partial, "ab", added)
                    known = now
                with contextlib.suppress(PermissionError):  # another program is just reading it
                    os.replace(partial, history)
                    return len(old) - len(kept)
            threading.Event().wait(0.1)
        return 0
    finally:
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)


def _write(path: Path, mode: str, content: bytes) -> None:
    with path.open(mode) as file:
        file.write(content)
        file.flush()
        os.fsync(file.fileno())
