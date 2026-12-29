"""Changes to saved meetings: the name of a speaker, and notes that are written again from the transcript.
Everything that changes a finished file goes through here, so two changes never undo each other."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from pathlib import Path
from typing import Callable, Iterator

from . import lmstudio
from .brain import NOTES_SECONDS, Brain
from .config import Config
from .meeting import (FileChanged, is_transcribed, is_unclear, rename_speaker, renamed, saved_path, split_notes,
                      text_for_notes, title_apart, with_notes, without_own_lines, write_whole)

log = logging.getLogger(__name__)

TURNED_OFF = "Turn on \"Tidy the text\" in Settings first. The same model writes the notes."
UNCLEAR = ("It isn't clear where the transcript starts, so some of it could be lost. Open the file, and leave one line "
           "\"## Transcript\", above everything that was said.")
CHANGED = "The meeting's file was changed in the meantime. Try again."
# Without a new request for this long, the job is given up. One request may take NOTES_SECONDS on the Mac and again
# with Claude, so notes in many parts are never cut off while they are coming in.
STALLED_SECONDS = 2 * NOTES_SECONDS + 60


class Busy(Exception):
    """The app can't restart now: something would be lost."""


class _RenameComing(OSError):
    """A speaker is being renamed, so the notes have to be written with the new name."""


class SavedMeetings:
    def __init__(self, cfg: Config, on_written: Callable[[str], None]) -> None:
        """on_written(message) is called when notes that were asked for again are there, or could not be written."""
        self._cfg, self._on_written = cfg, on_written
        self._deciding = threading.Lock()  # held for a moment, to decide whether a job may start
        self._changing = threading.Lock()  # held while a file is read and changed, not while the model writes
        self._job: dict | None = None  # the last time notes were asked for again
        self._renames: list[tuple[str, str]] = []  # names given since the model was given the transcript
        self._coming = 0  # renames in the meeting of the job that wait for the file
        self._landed = threading.Condition(self._deciding)
        self._paused = self._closing = False

    @property
    def job(self) -> dict | None:
        """The last request for new notes, for the window: number, id of the meeting, status ("writing", "done" or
        "failed") and why it failed."""
        job = self._job
        return dict(job) if job else None

    @property
    def writing(self) -> bool:
        job = self._job
        return job is not None and job["status"] == "writing"

    def pause(self) -> bool:
        """Start no job until resume(). False if one is running."""
        with self._deciding:
            self._paused = not self.writing
            return self._paused

    def resume(self) -> None:
        self._paused = False

    def rename(self, meeting_id: str, old: str, new: str) -> str | None:
        """Rename a speaker. Returns an error or None."""
        with self._deciding:  # told before it waits for the file, so that the job is not done without it
            coming = self._writes(meeting_id)
            self._coming += coming
        try:
            with self._changing:
                error = rename_speaker(self._cfg, meeting_id, old, new)
                if error is None and self._writes(meeting_id):
                    self._renames.append((old, new.strip()))  # the model was given the old name
            return error
        finally:
            with self._landed:
                self._coming -= coming
                self._landed.notify_all()

    def _writes(self, meeting_id: str) -> bool:
        job = self._job
        return job is not None and job["status"] == "writing" and job["id"] == meeting_id

    def write_notes(self, meeting_id: str) -> str | None:
        """Start writing the notes of a meeting again. Returns why that can't be done, or None: then `job` says how
        it goes. Asking again while they are being written or saved changes nothing."""
        if self._writes(meeting_id):  # without a lock: a click during the saving would wait, and then start another
            return None
        with self._deciding:
            if self._paused:
                return "Local Wisper is about to restart. Try again in a moment."
            if self.writing:
                if self._writes(meeting_id):
                    return None
                return "The notes of another meeting are being written. Try again when they are done."
            if not self._cfg.claude_enabled:
                return TURNED_OFF
            last = self._job
            self._job = {"number": last["number"] + 1 if last else 1, "id": meeting_id, "status": "writing",
                         "message": ""}
        try:
            problem = self._begin(meeting_id)
        except Exception:
            log.exception("Could not start writing the notes again")
            problem = "Something went wrong. Try again."
        if problem:
            self._job = last
        return problem or None

    def _begin(self, meeting_id: str) -> str:
        path = saved_path(self._cfg, meeting_id)
        with self._changing:
            try:
                before = path.read_bytes().decode("utf-8") if path else None
            except (OSError, ValueError):
                before = None
            if before is None:
                return "This meeting's file can't be read."
            if is_unclear(before):
                return UNCLEAR
            if not is_transcribed(before):
                return "There is no transcript to write notes from."
            self._renames = []
        threading.Thread(target=self._write, args=(path, before), name="notes again", daemon=True).start()
        return ""

    def stop(self) -> None:
        """The app is closing: a change being saved is finished, and nothing is changed after it."""
        with self._changing:
            self._closing = True

    def _write(self, path: Path, before: str) -> None:
        try:
            problem = self._until_saved(path, before)
        except Exception:
            log.exception("Could not write the notes again")
            problem = "Something went wrong."
        if self._closing:
            return
        message = f"The notes were not written. {problem} Nothing was changed." if problem else ""
        if problem:  # else it is done already, and another one may have begun
            self._job = {**self._job, "status": "failed", "message": message}
        log.info("Writing notes again: %s", problem or path.name)
        self._on_written(message or "The new meeting notes are ready")

    def _until_saved(self, path: Path, before: str) -> str:
        """Returns why the notes were not saved, or ""."""
        own_title = ""  # typed in the file by the owner meanwhile
        while True:
            title, body, problem = self._ask(before)
            if problem:
                return problem
            for _ in range(5):  # each time the file is changed, or a rename comes, at the very moment of saving
                with self._landed:
                    self._landed.wait_for(lambda: not self._coming, 10)
                with self._changing:
                    if self._closing:
                        return "Local Wisper was closed."
                    try:
                        raw = path.read_bytes()
                        now = raw.decode("utf-8")
                    except FileNotFoundError:
                        return "The meeting's file was deleted or moved."
                    except (OSError, ValueError):
                        return "The meeting's file can't be read."
                    for old, new in self._renames:
                        before = renamed(before, old, new)
                    (old_title, old_rest), (now_title, rest) = title_apart(before), title_apart(now)
                    if rest != old_rest:
                        return CHANGED
                    if own_title or now_title != old_title:
                        own_title = now_title
                    before = now
                    if self._renames:
                        self._renames = []
                        break  # the model was given the old names, so it has to write once more
                    try:
                        write_whole(path, with_notes(now, own_title or title, body), newline="", instead_of=raw,
                                    last_moment=self._last_moment)
                        return ""
                    except (FileChanged, _RenameComing):
                        continue
                    except FileNotFoundError:
                        return "The meeting's file was deleted or moved."
                    except OSError:
                        log.exception("Could not save the notes that were written again")
                        return "The file can't be saved. Is the disk full, or the file open in another program?"
            else:
                return CHANGED

    @contextlib.contextmanager
    def _last_moment(self) -> Iterator[None]:
        """Around saving the notes: then the job is done. Not if a rename is coming, which would find the old name in
        finished notes. One that comes later is about a meeting whose notes are done."""
        with self._deciding:
            if self._coming:
                raise _RenameComing
            yield
            self._job = {**self._job, "status": "done"}

    def _ask(self, before: str) -> tuple[str, str, str]:
        """(title, notes, "") from the model, or why there are none. If a speaker was renamed meanwhile the notes are
        of no use, and may be missing."""
        brain = Brain(self._cfg)  # its own: a meeting may be going on
        answer: list[str | None] = []
        over, given_up = threading.Event(), threading.Event()
        last_request = time.monotonic()

        def go_on() -> bool:
            nonlocal last_request
            last_request = time.monotonic()
            return not (given_up.is_set() or self._closing or self._renames)

        def ask() -> None:
            try:
                if self._cfg.mac_server:  # it may have been switched on since it was last found off
                    lmstudio.shared(self._cfg.mac_server, self._cfg.mac_model).forget()
                answer.append(brain.meeting_notes(text_for_notes(before), go_on=go_on))
            except Exception:
                log.exception("Could not write the notes again")
            finally:
                over.set()

        threading.Thread(target=ask, name="notes again: model", daemon=True).start()
        while not over.wait(max(0.0, last_request + STALLED_SECONDS - time.monotonic())):
            if time.monotonic() >= last_request + STALLED_SECONDS:
                given_up.set()
                return "", "", "The model took too long."
        if not answer:
            return "", "", "Something went wrong."
        if answer[0] is None:
            if brain.last_error is None:  # go_on() said no
                return "", "", ""
            if brain.last_error == lmstudio.NO_ANSWER:
                return "", "", "Your Mac isn't answering. Check that it is on, then try again."
            return "", "", f"{brain.last_error}."
        title, body = split_notes(answer[0])
        body = without_own_lines(body)
        return title, body, "" if body or self._renames else "The model sent back no notes."
