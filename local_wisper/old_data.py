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
from typing import Callable

from .config import DATA_DIR

log = logging.getLogger(__name__)

LOOK_EVERY = 3600.0  # seconds
# {"last": the last date, "gaps": [[when, seconds that the app could not account for], ...]}
CLOCK_FILE = DATA_DIR / "clock.json"
history_lock = threading.Lock()  # held while an entry is added, and for the moment in which the new history replaces the old
_DAY = 86400.0
KEEP = 90 * _DAY + 26 * 3600  # what the app wrote has no time zone, and two of those differ by at most 26 hours
_CLOSED = 3 * _DAY  # how long the app can have been closed for that time to count
_SLACK = 600.0  # seconds that the PC's clock may differ from the time that really went by
_NAME_DATE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{6}(?=-)")


class Clock:
    """Says what is too old, also if the PC's clock was wrong. Time that the app can't account for never counts as age: a jump
    of the clock, or days in which the app was closed, as those look the same as a clock that was put right. So what was
    made before such a gap has to look older by the size of the gap, until 90 days that do count have gone by since."""

    def __init__(self, history: Path) -> None:
        """Before anything gets a date: a first entry with a wrong date must not be all that says what the last date was."""
        self._lock = threading.Lock()  # for everything below. Sound that comes in waits for it, so no file is used under it
        self._saving = threading.Lock()  # taken before _lock, if both
        last, self._gaps = _read_clock(history)  # gaps: (when, seconds), by what the PC's clock says now
        self._last, running = time.time(), time.monotonic()  # what the PC's clock said last (seconds since 1970)...
        self._ahead = self._last - running  # ...and how far it is ahead of time.monotonic(): it changes when the clock jumps
        self._jumped = False  # since the last limit()
        if not -_SLACK <= self._last - last <= _CLOSED:
            self._add_gap(self._last - last)
        self._save()

    def now(self) -> float:
        """The time (seconds since 1970) for something that gets a date now."""
        now = time.time()
        self.check(now, time.monotonic())
        return now

    def check(self, date: float, running: float) -> None:
        """Something gets this date, of when time.monotonic() was `running`. A jump of the clock is saved first."""
        with self._lock:
            jumped = self._look(date, running)
        if jumped:
            self._save()

    def jumped(self) -> bool:
        """Whether the clock jumped since limit() said what is too old."""
        self.now()
        return self._jumped

    def limit(self) -> float | None:
        """What was made before this moment (seconds since 1970) is too old. None if nothing may be deleted now."""
        with self._lock:
            now = time.time()
            self._look(now, time.monotonic())
            self._jumped = False
            self._gaps = [(when, seconds) for when, seconds in self._gaps if now - when < KEEP]
            before = now - KEEP - sum(seconds for _, seconds in self._gaps)
        return before if self._save() else None  # else the next start would know nothing of a gap

    def _look(self, date: float, running: float) -> bool:
        self._last, jump = date, date - running - self._ahead
        if abs(jump) <= _SLACK:
            return False
        self._ahead += jump
        self._add_gap(jump)
        return True

    def _add_gap(self, seconds: float) -> None:
        """The others move along, so that this time does not count for them. It counts for nothing if the clock went back, but
        to be safe that is a gap too."""
        self._gaps = [(when + seconds, size) for when, size in self._gaps] + [(self._last, abs(seconds))]
        self._jumped = True
        log.info("%d days are not accounted for, so what is older than that is kept longer", round(abs(seconds) / _DAY))

    def _save(self) -> bool:
        partial = CLOCK_FILE.with_name(CLOCK_FILE.name + ".tmp")
        with self._saving:
            with self._lock:
                content = json.dumps({"last": self._last, "gaps": self._gaps})
            try:
                partial.write_text(content, encoding="utf-8")
                os.replace(partial, CLOCK_FILE)
                return True
            except OSError:
                log.warning("Could not save the last date", exc_info=True)
                return False


def _read_clock(history: Path) -> tuple[float, list[tuple[float, float]]]:
    """The last date and the gaps. If nothing says what the last date was, it is 1970: a gap larger than any age."""
    try:
        try:
            read = json.loads(CLOCK_FILE.read_bytes())
        except FileNotFoundError:  # the very first start: the app was last used when the newest entry was made
            return max([made for line in _lines(history) if (made := _entry_date(line)) is not None], default=0.0), []
        gaps = [(when, seconds) for when, seconds in read["gaps"]]
        if all(map(_is_time, [read["last"], *(number for gap in gaps for number in gap)])):
            return read["last"], gaps
        log.warning("The file about the clock is damaged")
    except Exception:  # whatever it is, the app has to start
        log.warning("Could not read what the last date was", exc_info=True)
    return 0.0, []


def _is_time(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


# --- failed recordings and pieces ---


def name_date(name: str) -> float | None:
    """When the sound with this name, or code, was made (seconds since 1970). None if the name does not say."""
    found = _NAME_DATE.match(name)
    return date_in(found[0], "%Y%m%d-%H%M%S-%f") if found else None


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


def date_in(text: str, form: str) -> float | None:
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


def read_entry(line: bytes) -> dict | None:
    """The entry in this line, or None if it is damaged."""
    try:
        entry = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    return entry if isinstance(entry, dict) else None


def _entry_date(line: bytes) -> float | None:
    made = (read_entry(line) or {}).get("time")
    return date_in(made, "%Y-%m-%dT%H:%M:%S") if isinstance(made, str) else None


def add_entry(history: Path, entry: dict) -> None:
    with history_lock, history.open("a+b") as file:
        end = b""
        if file.seek(0, os.SEEK_END):
            file.seek(-1, os.SEEK_END)
            if file.read(1) != b"\n":  # a crash cut the last line off: this one must not end up in it
                end = os.linesep.encode()
        file.write(end + (json.dumps(entry, ensure_ascii=False) + os.linesep).encode("utf-8"))


def delete_entries(history: Path, before: float, stop: Callable[[], bool]) -> int:
    """Delete the entries made before this moment. Returns how many. The other lines stay, letter for letter. The new
    history is written beside the old one, which it replaces at once when it is on the disk: so a crash leaves one of the
    two, whole. Entries can be added meanwhile. Nothing is replaced once stop() says so."""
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
                if stop():
                    return 0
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
