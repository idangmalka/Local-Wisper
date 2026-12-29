"""Changes to saved meetings: the name of a speaker, notes that are written again from the transcript, and pieces that are
written down after all.
Everything that changes a finished file goes through here, so two changes never undo each other."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Callable, Iterator

from . import lmstudio, old_data, pieces
from .brain import NOTES_SECONDS, Brain
from .config import Config
from .meeting import (FileChanged, is_transcribed, failed_pieces, is_unclear, rename_speaker, renamed, saved_path,
                      split_notes, text_for_notes, title_apart, with_notes, with_piece, without_own_lines, without_phantoms,
                      write_whole)
from .stt import GaveWay, NotAnswering, SpeechError, Transcriber

log = logging.getLogger(__name__)

TURNED_OFF = "Turn on \"Tidy the text\" in Settings first. The same model writes the notes."
UNCLEAR = ("It isn't clear where the transcript starts, so some of it could be lost. Open the file, and leave one line "
           "\"## Transcript\", above everything that was said.")
CHANGED = "The meeting's file was changed in the meantime. Try again."
GONE = "The meeting's file was deleted or moved."
UNSAVED = "The file can't be saved. Is the disk full, or the file open in another program?"
MEETING_FIRST = "A meeting is being recorded or its notes are being written, and that comes first. Try again when it is done."
NO_PLACE = ("The line about it is not in the transcript exactly once, or its words were filled in before, so nothing was "
            "filled in.")
UNREACHABLE = "The sound can't be reached just now. Try again in a moment."
NOTES_TOO = " The notes did not change: have them written again to include this."
CLOSED = "Local Wisper was closed."
# Without a new request for this long, the job is given up. One request may take NOTES_SECONDS on the Mac and again
# with Claude, so notes in many parts are never cut off while they are coming in.
STALLED_SECONDS = 2 * NOTES_SECONDS + 60


def _count(number: int) -> str:
    return f"{number} {'piece is' if number == 1 else 'pieces are'}"


class Busy(Exception):
    """The app can't restart now: something would be lost."""


class _RenameComing(OSError):
    """A speaker is being renamed, so the notes have to be written with the new name."""


class SavedMeetings:
    def __init__(self, cfg: Config, on_written: Callable[[str], None], stt: Transcriber,
                 in_the_way: Callable[[], str]) -> None:
        """on_written(message) is called when notes that were asked for again are there, or could not be written, and
        when pieces were tried again. in_the_way() says what needs the speech engine first: "dictation", "meeting" or
        "" for nothing."""
        self._cfg, self._on_written, self._stt, self._in_the_way = cfg, on_written, stt, in_the_way
        self._pieces_job: dict | None = None  # the last time pieces were tried again
        self._failures: Counter[str] = Counter()  # code of a piece -> how often it failed again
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

    @property
    def pieces_job(self) -> dict | None:
        """The last request to try pieces again, for the window: number, id of the meeting, status ("trying" or
        "done"), how many there are and which one it is at, and at the end what came of it and whether any are left."""
        job = self._pieces_job
        return dict(job) if job else None

    @property
    def trying(self) -> bool:
        job = self._pieces_job
        return job is not None and job["status"] == "trying"

    @property
    def doing(self) -> str:
        """What would be lost by a restart, or ""."""
        if self.writing:
            return "Meeting notes are being written"
        return "Pieces of a meeting are being tried again" if self.trying else ""

    def pause(self) -> str:
        """Start no job until resume(). If one is running nothing is paused, and the answer says what it does."""
        with self._deciding:
            doing = self.doing
            self._paused = not doing
            return doing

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
            if self._tries(meeting_id):
                return "The missing pieces of this meeting are being tried again. Write the notes when that is done."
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

    # --- pieces that could not be written down ---

    def _tries(self, meeting_id: str) -> bool:
        return self.trying and self._pieces_job["id"] == meeting_id

    def try_pieces(self, meeting_id: str) -> str | None:
        """Start writing down the failed pieces of a meeting. Returns why that can't be done, or None: then
        `pieces_job` says how it goes. Asking again while it goes on changes nothing."""
        with self._deciding:
            if self._paused:
                return "Local Wisper is about to restart. Try again in a moment."
            if self._tries(meeting_id):
                return None
            if self.trying:
                return "The pieces of another meeting are being tried again. Try again when that is done."
            if self._writes(meeting_id):
                return "The notes of this meeting are being written. Try again when they are done."
            if self._in_the_way() == "meeting":
                return MEETING_FIRST
            failed = failed_pieces(self._cfg)
            if failed.codes is None:
                return UNREACHABLE
            found = failed.waiting.get(meeting_id)
            if not found:
                return "There is no sound of missing pieces any more."
            # What failed before comes last: a piece that brings the engine down must not keep it from the others.
            found.sort(key=lambda piece: (self._failures[piece.code], piece.code))
            last = self._pieces_job
            self._pieces_job = {"number": last["number"] + 1 if last else 1, "id": meeting_id, "status": "trying",
                                "total": len(found), "at": 1, "message": "", "left": 0}
            try:
                threading.Thread(target=self._try, args=(meeting_id, found), name="pieces again", daemon=True).start()
            except RuntimeError:
                log.exception("Could not start trying pieces again")
                self._pieces_job = last
                return "Something went wrong. Try again."
        return None

    def _try(self, meeting_id: str, found: list[pieces.Piece]) -> None:
        done: Counter[bool] = Counter()  # whether there were words in it -> how many pieces
        try:
            problem = self._try_each(saved_path(self._cfg, meeting_id), found, done)
        except Exception:
            log.exception("Could not try pieces again")
            problem = "Something went wrong."
        if self._closing:
            return
        left = len(found) - done.total()
        said = []
        if done[True]:
            said.append(f"{_count(done[True])} now in the transcript.")
        if done[False]:
            said.append(f"{_count(done[False])} without speech, so nothing is missing there.")
        if left:
            said.append(f"{_count(left)} still not written down. {problem} The sound is kept.")
        message = " ".join(said) + (NOTES_TOO if done[True] else "")
        self._pieces_job = {**self._pieces_job, "status": "done", "message": message, "left": left}
        log.info("Pieces tried again: %d written down, %d without speech, %d left", done[True], done[False], left)
        self._on_written(message)

    def _try_each(self, path: Path, found: list[pieces.Piece], done: Counter[bool]) -> str:
        """Returns why some are left, or ""."""
        problem, in_a_row = "", 0
        for at, piece in enumerate(found, 1):
            self._pieces_job = {**self._pieces_job, "at": at}
            words = None
            while words is None:
                while (first := self._in_the_way()) == "dictation" and not self._closing:
                    time.sleep(0.05)
                if self._closing:
                    return CLOSED
                if first:
                    return MEETING_FIRST
                try:
                    words = without_phantoms(self._stt.transcribe_meeting(
                        pieces.sound(piece), give_way=lambda: self._closing or bool(self._in_the_way())))
                except GaveWay:
                    continue  # from the start, once the other is done
                except Exception as exc:
                    if isinstance(exc, SpeechError):
                        log.warning("A piece failed again: %s", exc.detail)
                    else:
                        log.exception("Could not try a piece again")
                    before, problem = problem, f"{exc}." if isinstance(exc, SpeechError) else "Something went wrong."
                    self._failures[piece.code] += 1
                    in_a_row = in_a_row + 1 if problem == before else 1
                    if in_a_row == (2 if isinstance(exc, NotAnswering) else 3):  # it is not this piece
                        return problem
                    break
            if words is None:
                continue
            in_a_row = 0
            stop = self._put_in(path, piece, words)
            if stop == NO_PLACE:
                problem = stop
            elif stop:
                return stop
            else:
                done[bool(words)] += 1
        return problem

    def _put_in(self, path: Path, piece: pieces.Piece, words: str) -> str:
        """Save the words of a piece in the transcript, and only then delete its sound. Returns why not, or ""."""
        for _ in range(5):  # each time the file is changed at the very moment of saving
            with self._changing:
                if self._closing:
                    return CLOSED
                try:
                    raw = path.read_bytes()
                    now = raw.decode("utf-8")
                    if is_unclear(now):
                        return UNCLEAR
                    new = with_piece(now, piece, words)
                    if new is None:
                        return NO_PLACE
                    write_whole(path, new, newline="", instead_of=raw)
                except FileChanged:
                    continue
                except FileNotFoundError:
                    return GONE
                except ValueError:
                    return "The meeting's file can't be read."
                except OSError:
                    log.exception("Could not save a piece that was tried again")
                    return UNSAVED
                self._delete_written()
                return ""
        return CHANGED

    def _delete_written(self) -> None:
        """Delete the sounds whose words are in a transcript, as the files on the disk say."""
        for piece in failed_pieces(self._cfg, fresh=True).written:
            pieces.forget(piece)

    def delete_old_pieces(self, before: float, going_on: str = "") -> int:
        """Delete the sound of pieces that began before this moment, also if no transcript says anything of them. None
        while pieces are being tried again: the next look does it. Nor of the meeting that is `going_on` (its id): the clock
        can have been wrong when they were made. Returns how many."""
        count = 0
        with self._deciding:  # so no job can start meanwhile
            if self.trying:
                return 0
            for path in old_data.files(pieces.FOLDER, pieces.NAME, before):
                if going_on and path.stem.endswith(f" {going_on}"):
                    continue
                try:
                    path.unlink(missing_ok=True)
                    count += 1
                except OSError:  # in use by another program: the next look tries again
                    log.warning("Could not delete an old piece of a meeting", exc_info=True)
            if count and (tried := self._pieces_job) and tried["left"]:
                self._pieces_job = {**tried, "message": "", "left": 0}  # it says that the sound is kept
        return count

    def clear_up(self) -> None:
        """When the app starts: what a crash left behind."""
        try:
            pieces.sweep()
            self._delete_written()
        except Exception:
            log.exception("Could not clear up the failed pieces of meetings")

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
                        return CLOSED
                    try:
                        raw = path.read_bytes()
                        now = raw.decode("utf-8")
                    except FileNotFoundError:
                        return GONE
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
                        return GONE
                    except OSError:
                        log.exception("Could not save the notes that were written again")
                        return UNSAVED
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
            if (tried := self._pieces_job) and tried["id"] == self._job["id"]:
                self._pieces_job = {**tried, "message": tried["message"].removesuffix(NOTES_TOO)}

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
