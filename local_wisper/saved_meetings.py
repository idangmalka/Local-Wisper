"""Changes to saved meetings: the name of a speaker, and notes that are written again from the transcript.
Everything that changes a finished file goes through here, so two changes never undo each other."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Callable

from . import lmstudio
from .brain import Brain
from .config import Config
from .meeting import (is_transcribed, read_saved, rename_speaker, renamed, renamed_notes, saved_path, split_notes,
                      text_for_notes, title_apart, with_notes, without_own_lines, write_whole)

log = logging.getLogger(__name__)

TURNED_OFF = "Turn on \"Tidy the text\" in Settings first. The same model writes the notes."


class SavedMeetings:
    def __init__(self, cfg: Config, on_written: Callable[[str], None]) -> None:
        """on_written(message) is called when notes that were asked for again are there, or could not be written."""
        self._cfg, self._on_written = cfg, on_written
        self._changing = threading.Lock()  # held while a file is read and changed, not while the model writes
        self._job: dict | None = None  # the last time notes were asked for again
        self._renames: list[tuple[str, str]] = []  # names given since then
        self._closing = False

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

    def rename(self, meeting_id: str, old: str, new: str) -> str | None:
        """Rename a speaker. Returns an error or None."""
        with self._changing:
            error = rename_speaker(self._cfg, meeting_id, old, new)
            if error is None and self.writing and self._job["id"] == meeting_id:
                self._renames.append((old, new.strip()))  # the model was given the old name
        return error

    def write_notes(self, meeting_id: str) -> str | None:
        """Start writing the notes of a meeting again. Returns why that can't be done, or None: then `job` says how
        it goes. Asking again while they are being written changes nothing."""
        with self._changing:
            if self.writing:
                if self._job["id"] == meeting_id:
                    return None
                return "The notes of another meeting are being written. Try again when they are done."
            if not self._cfg.claude_enabled:
                return TURNED_OFF
            path = saved_path(self._cfg, meeting_id)
            try:
                before = read_saved(path) if path else None
            except (OSError, ValueError):
                before = None
            if before is None:
                return "This meeting's file can't be read."
            if not is_transcribed(before):
                return "There is no transcript to write notes from."
            self._renames = []
            number = self._job["number"] + 1 if self._job else 1
            self._job = {"number": number, "id": meeting_id, "status": "writing", "message": ""}
        threading.Thread(target=self._write, args=(path, before), name="notes again", daemon=True).start()
        return None

    def stop(self) -> None:
        """The app is closing: a change being saved is finished, and nothing is changed after it."""
        with self._changing:
            self._closing = True

    def _write(self, path: Path, before: str) -> None:
        try:
            title, body, problem = self._ask(before)
        except Exception:
            log.exception("Could not write the notes again")
            title, body, problem = "", "", "Something went wrong."
        with self._changing:
            if self._closing:
                return
            if not problem:
                try:
                    problem = self._save(path, before, title, body)
                except Exception:
                    log.exception("Could not save the notes that were written again")
                    problem = "Something went wrong."
            message = f"The notes were not written. {problem} Nothing was changed." if problem else ""
            self._job = {**self._job, "status": "failed" if problem else "done", "message": message}
        log.info("Writing notes again: %s", problem or path.name)
        self._on_written(message or "The new meeting notes are ready")

    def _ask(self, before: str) -> tuple[str, str, str]:
        """(title, notes, "") from the model, or why there are none."""
        if self._cfg.mac_server:  # it may have been switched on since it was last found off
            lmstudio.shared(self._cfg.mac_server, self._cfg.mac_model).forget()
        brain = Brain(self._cfg)  # its own: a meeting may be going on
        notes = brain.meeting_notes(text_for_notes(before))
        if notes is None:
            if brain.last_error == lmstudio.NO_ANSWER:
                return "", "", "Your Mac isn't answering. Check that it is on, then try again."
            return "", "", f"{brain.last_error}."
        title, body = split_notes(notes)
        body = without_own_lines(body)
        return title, body, "" if body else "The model sent back no notes."

    def _save(self, path: Path, before: str, title: str, body: str) -> str:
        """Put the new notes in the file as it is now. Returns why not, or ""."""
        try:
            now = read_saved(path)
        except FileNotFoundError:
            return "The meeting's file was deleted or moved."
        except (OSError, ValueError):
            return "The meeting's file can't be read."
        for old, new in self._renames:
            before = renamed(before, old, new)
            title, body = renamed_notes(title, old, new), renamed_notes(body, old, new)
        old_title, old_rest = title_apart(before)
        own_title, rest = title_apart(now)
        if rest != old_rest:
            return "The meeting's file was changed in the meantime. Try again."
        if own_title != old_title:
            title = own_title  # typed in the file by the owner just now
        try:
            write_whole(path, with_notes(now, title, body), newline="")
        except OSError:
            log.exception("Could not save the notes that were written again")
            return "The file can't be saved. Is the disk full, or the file open in another program?"
        return ""
