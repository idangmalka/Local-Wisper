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
# {"last": the date of the last look, "wait": seconds in which nothing may be deleted yet, "behind": the clock went back}
CLOCK_FILE = DATA_DIR / "clock.json"
history_lock = threading.Lock()  # held while an entry is added, and for the moment in which the new history replaces the old
_DAY = 86400.0
KEEP = 90 * _DAY + 26 * 3600  # what the app wrote has no time zone, and two of those differ by at most 26 hours
_AHEAD = 3 * _DAY  # how long the app can have been closed without any doubt about the date
_SLACK = 600.0  # seconds that the PC's clock may differ from the time that really went by
_NAME_DATE = re.compile(r"\d{8}-\d{6}-\d{6}(?=-)")


class Clock:
    """Says what is too old, unless the PC's clock may be wrong. Every jump of the clock starts a wait in which nothing is
    deleted, and which goes on after a restart. If the clock was behind, what was made then looks older than it is: so the
    wait is as long as things are kept, and by then it is really that old. Time in which the app was closed counts too. But
    after days of that, as after a holiday, the app has to run for a day first: its clock may be ahead. And if the clock
    went back before, those days can be the moment that it was put right, which is a jump as well."""

    def __init__(self, history: Path) -> None:
        self._history = history
        self._lock = threading.Lock()  # for everything below. Sound that comes in waits for it, so it is never held for long
        self._last = 0.0  # what the PC's clock said last (seconds since 1970)
        self._gap: float | None = None  # the same less time.monotonic(): it changes when the clock jumps. None: not read yet
        self._behind = False  # the clock went back, and was not put forward again since then
        self._wait = 0.0  # seconds that the app still has to run before something may be deleted...
        self._counted = 0.0  # ...at this moment of time.monotonic()

    def now(self) -> float:
        """The time (seconds since 1970) for something that gets a date now."""
        now = time.time()
        self.check(now, time.monotonic())
        return now

    def check(self, date: float, running: float) -> None:
        """Something gets this date, of when time.monotonic() was `running`. A jump of the clock is saved first. Whatever
        goes wrong here, the words or the sound that get the date are not lost."""
        with self._lock:
            try:
                if self._jumped(date, running, None):
                    self._save()
            except Exception:  # the clock may be behind, and nobody can say so later
                self._wait, self._counted = KEEP, running
                log.warning("Could not find out whether the PC's clock is right", exc_info=True)

    def in_doubt(self) -> bool:
        """Whether the clock jumped since limit() said what is too old."""
        self.now()
        return self._wait > 0

    def limit(self) -> float | None:
        """What was made before this moment (seconds since 1970) is too old. None if nothing may be deleted now. OSError if
        that can't be found out."""
        read = _read_clock(self._history) if self._gap is None else None  # not under the lock: a long history takes a while
        with self._lock:
            now, running = time.time(), time.monotonic()
            self._jumped(now, running, read)
            self._wait = max(0.0, self._wait - (running - self._counted))
            self._counted = running
            # If it can't be saved, the next start would know nothing of this.
            return now - KEEP if self._save() and not self._wait else None

    def _jumped(self, date: float, running: float, read: tuple[float, float, bool] | None) -> bool:
        gap = date - running
        if self._gap is None:
            last, wait, self._behind = read or _read_clock(None) or (date, KEEP, False)
            moved = date - last
            jumped = moved < -_SLACK or moved > _AHEAD and self._behind
            self._wait = max(self._wait, wait - moved, _DAY if moved > _AHEAD else min(wait, _DAY))
            self._counted = running
        else:
            moved = gap - self._gap
            jumped = abs(moved) > _SLACK
        self._last, self._gap = date, gap
        if jumped:
            self._behind = moved < 0 or self._behind and moved <= _AHEAD
            self._wait, self._counted = KEEP, running
            log.info("The PC's clock jumped: nothing old is deleted for the next %d days", round(KEEP / _DAY))
        return jumped

    def _save(self) -> bool:
        partial = CLOCK_FILE.with_name(CLOCK_FILE.name + ".tmp")
        try:
            partial.write_text(json.dumps({"last": self._last, "wait": self._wait, "behind": self._behind}), encoding="utf-8")
            os.replace(partial, CLOCK_FILE)
            return True
        except OSError:
            log.warning("Could not save the date of this look", exc_info=True)
            return False


def _read_clock(history: Path | None) -> tuple[float, float, bool] | None:
    """The last date, the wait, and whether the clock went back. None if nothing says so: then it may be behind just now."""
    try:
        content = CLOCK_FILE.read_bytes()
    except FileNotFoundError:  # the very first look: the app was last used when the newest entry was made
        dates = [made for line in _lines(history) if (made := _entry_date(line)) is not None] if history else []
        return (max(dates), 0.0, False) if dates else None
    try:
        read = json.loads(content)
        if _is_time(read["last"]) and _is_time(read["wait"]) and type(read["behind"]) is bool:
            return read["last"], read["wait"], read["behind"]
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        pass
    log.warning("The file about the clock is damaged")
    return None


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
