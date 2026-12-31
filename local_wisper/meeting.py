"""Meeting notes: record the microphone ("Me") and system audio ("Others") separately,
transcribe in short chunks while the meeting runs, keep a rolling summary, and have
the language model write the final notes when it ends."""

from __future__ import annotations

import contextlib
import ctypes
import functools
import logging
import os
import queue
import re
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Container, Iterator, NamedTuple, TextIO

import numpy as np

from . import old_data, pieces
from .audio import SAMPLE_RATE, plain_name
from .brain import Brain
from .config import DATA_DIR, Config
from .echo import EchoFilter, Heard, Moment, speech_frames
from .stt import SpeechError, Transcriber

log = logging.getLogger(__name__)

_BLOCK = int(0.3 * SAMPLE_RATE)
_MIN_CHUNK = 5 * SAMPLE_RATE  # after this, cut at the next pause so text shows up quickly
_MAX_CHUNK = 22 * SAMPLE_RATE  # Whisper works in 30 s windows
_KEPT_BACK = 10  # blocks (3 s) that stay for the next chunk when speech has no pause, so its end is never a tiny chunk
_QUIET = 0.012  # block peak below this counts as a pause
_DOUBT = 4  # quiet blocks (1.2 s) after which sound that may be from the speakers is dropped, if nothing surer came
_SUMMARY_EVERY = 45.0  # seconds between rolling summaries
# Whole-chunk outputs Whisper is known to produce from noise rather than speech.
_PHANTOMS = {"thank you", "thanks", "thank you very much", "thanks for watching", "okay", "ok", "you", "bye", ""}
_SUFFIX = " meeting.md"
_NUMBERED = re.compile(r"(.+) \((\d+)\)")  # the second meeting of a minute is "... 1000 (2) meeting.md"
_LINE = re.compile(r"^\*\*\[(\d\d:\d\d:\d\d)\] ([^:*]+):\*\* (.*)$")

# What the owner reads about a side that stopped being recorded, during the meeting and in the saved file.
_GAPS = {"Me": "Your microphone was not recorded from {}, so what you said after that is missing.",
         # Without the speakers the microphone is no longer ignored while they play, so it can hear them.
         "Others": "The speakers were not recorded from {}, so the other side may be missing after that, "
                   "or be written down as \"Me\"."}
# The same for another microphone than the chosen one, with its name. It is told in the same places.
_INSTEAD = '"{}" was recorded, because the microphone chosen in Settings could not be used.'
_GAP = re.compile("|".join(re.escape(f"_{said}_").replace(re.escape("{}"), value) for said, value in
                           [*((gap, r"\d\d:\d\d:\d\d") for gap in _GAPS.values()), (_INSTEAD, ".+")]))
# Where a piece is missing that could not be written down. Its sound, if that could be kept, has the same code.
_MISSING = "_[{}] {}: not written down (piece {})_"
_PIECE = re.compile(rf"_\[(\d\d:\d\d:\d\d)\] ([^:*\n]+): not written down \(piece ({pieces.CODE})\)_")
# Below the words of a piece that was written down after all: the proof that its sound can go. Markdown does not show it.
_WRITTEN = "<!-- piece {} -->"
_WRITTEN_CODE = re.compile(rf"<!-- piece ({pieces.CODE}) -->")
_HEADING = re.compile(r"^## Transcript[ \t]*\r?$", re.M)
_DATE = re.compile(r"_\d{4}-\d\d-\d\d \d\d:\d\d( · \d+ min)?_")


def notes_folder(cfg: Config) -> Path:
    if cfg.meeting_folder:
        return Path(cfg.meeting_folder).expanduser()
    return Path.home() / "Documents" / "Meeting Notes"


def without_phantoms(text: str) -> str:
    """What was said in a piece, or "" if Whisper made it up from noise."""
    return "" if text.lower().strip(" .!") in _PHANTOMS else text


def _new_file(folder: Path, started: datetime, taken: Container[str] = ()) -> tuple[Path, TextIO]:
    """A new file for a meeting, open for writing. No other file has its name, also if another meeting began in the same minute.
    Nor is it one of those `taken`."""
    name, number = f"{started:%Y-%m-%d %H%M}", 1
    while True:
        path = folder / f"{name}{f' ({number})' if number > 1 else ''}{_SUFFIX}"
        if path.name in taken:
            number += 1
            continue
        try:
            return path, path.open("x", encoding="utf-8")  # fails if the file is there
        except FileExistsError:
            number += 1


def _began(name: str) -> tuple[datetime, int]:
    """The minute a meeting began and its number within that minute, from its file name. ValueError if it has none."""
    name = name[: -len(_SUFFIX)]
    numbered = _NUMBERED.fullmatch(name)
    name, number = (numbered[1], int(numbered[2])) if numbered else (name, 1)
    return datetime.strptime(name, "%Y-%m-%d %H%M"), number


def _head(lines: list[str]) -> tuple[int | None, list[int]]:
    """Which of the lines before the transcript is the title, if there is one, and which the app wrote below it: the
    date and the gaps. They count wherever they are above the first heading of the notes; what looks like them further
    down is part of the notes."""
    title, marked, own = None, False, []
    for i, line in enumerate(line.strip().strip("\ufeff") for line in lines):
        if _DATE.fullmatch(line) or _GAP.fullmatch(line):
            own.append(i)
        elif line.startswith("# ") and not marked:
            title, marked = i, True
        elif line.startswith("#"):
            break
        elif line and title is None and not own:
            title = i  # typed without the "# "
    return title, own


def _is_said(line: str) -> bool:
    return bool(_LINE.match(line.strip()))


def split_notes(notes: str) -> tuple[str, str]:
    """The model starts the notes with a '# Title' line; separate it from the body. What looks like the transcript in
    them is written another way, so that it is always clear where the real one starts."""
    lines = ["### Transcript" if _HEADING.fullmatch(line) else
             _LINE.sub(r"[\1] \2: \3", line.strip()) if _is_said(line) else line for line in notes.strip().splitlines()]
    first, _, rest = "\n".join(lines).partition("\n")
    if first.startswith("# "):
        return first[2:].strip(), rest.strip()
    return "", "\n".join(lines)


def _files(cfg: Config) -> list[tuple[datetime, int, Path]]:
    """The files of the saved meetings, newest first, each after what its name says."""
    folder, found = notes_folder(cfg), []
    if folder.is_dir():
        for path in folder.glob(f"*{_SUFFIX}"):
            with contextlib.suppress(ValueError):
                found.append((*_began(path.name), path))
    return sorted(found, reverse=True)


class FailedPieces(NamedTuple):
    """The failed pieces of all meetings at one moment. Only the code in the transcript of a file says where a piece
    belongs, never the name of the file."""
    codes: set[str] | None  # of all sounds; None if their folder can't be read just now
    waiting: dict[str, list[pieces.Piece]]  # meeting id -> pieces with a line in its transcript
    written: list[pieces.Piece]  # their words are in a transcript, and no line waits for them: the sound can go
    loose: Counter[str]  # name of the meeting it was saved for -> pieces of which no transcript says anything

    def count(self, meeting_id: str) -> int | None:
        return None if self.codes is None else len(self.waiting.get(meeting_id, ()))

    def about(self, meeting_id: str, missing: set[str]) -> list[str]:
        """What the owner reads about pieces that can't be tried again. `missing`: the codes in the transcript."""
        if self.codes is None:
            return ["Some pieces are not written down, and their sound can't be reached just now."] if missing else []
        without = missing - self.codes
        deleted = {code for code in without if old_data.sound_is_gone(code, datetime.now().timestamp())}
        said = [lost_pieces(len(lost))] if (lost := without - deleted) else []
        if deleted:
            said.append(deleted_pieces(len(deleted)))
        if count := self.loose[meeting_id]:
            said.append(f"The sound of {count} {'piece' if count == 1 else 'pieces'} was saved for a meeting with this file "
                        "name, but the transcript has no line for it. It is kept, and nothing is filled in.")
        return said


def failed_pieces(cfg: Config, fresh: bool = False) -> FailedPieces:
    """`fresh`: read every file now. To delete a sound, the time of a file is not enough: an old copy can have the same."""
    try:
        kept = pieces.kept()
    except OSError:
        log.debug("Could not list the failed pieces of meetings", exc_info=True)  # the window asks every second
        return FailedPieces(None, {}, [], Counter())
    failed = FailedPieces({piece.code for piece in kept}, {}, [], Counter())
    codes = {path.name: _codes(path, fresh) for *_when, path in _files(cfg)} if kept else {}
    unread = None in codes.values()  # such a file may need any of the sounds
    for piece in kept:
        waits_in = [name for name, found in codes.items() if found and piece.code in found[0]]
        for name in waits_in:
            failed.waiting.setdefault(name, []).append(piece)
        if waits_in or unread:
            continue
        if any(piece.code in written for _missing, written in codes.values()):
            failed.written.append(piece)
        else:
            failed.loose[piece.meeting] += 1
    return failed


def _codes(path: Path, fresh: bool) -> tuple[frozenset[str], frozenset[str]] | None:
    """The codes in the transcript of this file: of missing pieces, and of those written down after all. None if it can't
    be read."""
    try:
        return _codes_in.__wrapped__(path, "") if fresh else _codes_in(path, _saved(path))
    except (OSError, ValueError):
        return None


@functools.lru_cache(maxsize=1000)  # the window asks every second
def _codes_in(path: Path, _version: str) -> tuple[frozenset[str], frozenset[str]]:
    transcript = _parts(path.read_text(encoding="utf-8"))[1]
    return frozenset(match[3] for match in _PIECE.finditer(transcript)), frozenset(_WRITTEN_CODE.findall(transcript))


def lost_pieces(count: int) -> str:
    """What the owner reads about pieces of which there is no sound either."""
    if count == 1:
        return "1 piece of what was said is lost: it could not be written down, and there is no sound of it."
    return f"{count} pieces of what was said are lost: they could not be written down, and there is no sound of them."


def deleted_pieces(count: int) -> str:
    """The same for pieces whose sound was not kept any longer."""
    if count == 1:
        return "1 piece of what was said is not written down, and its sound is gone: such sound is kept for 90 days."
    return (f"{count} pieces of what was said are not written down, and their sound is gone: such sound is kept for 90 "
            "days.")


def list_meetings(cfg: Config, failed: FailedPieces | None = None) -> list[dict]:
    """Saved meetings, newest first. "pieces" is None if it is not known how many can be tried again."""
    meetings = []
    failed = failed or failed_pieces(cfg)
    for when, _number, path in _files(cfg)[:300]:
        try:
            saved = _saved(path)
            with path.open(encoding="utf-8") as fh:
                line = fh.readline()
            title = "" if _head([line])[0] is None else line.lstrip("\ufeff# ").strip()
        except (OSError, ValueError):
            continue
        meetings.append({"id": path.name, "title": title or "Meeting", "when": when.timestamp(),
                         "saved": saved, "pieces": failed.count(path.name)})
    return meetings


def saved_path(cfg: Config, meeting_id: str) -> Path | None:
    """Where the meeting with this id is saved, or None if no meeting can have this id."""
    if not meeting_id.endswith(_SUFFIX) or Path(meeting_id).name != meeting_id:
        return None
    try:
        _began(meeting_id)
    except ValueError:
        return None
    return notes_folder(cfg) / meeting_id


def _saved(path: Path) -> str:
    """Another text every time the file is saved. Ask for it before reading, so that no change is missed."""
    return str(path.stat().st_mtime_ns)


def _sections(text: str) -> tuple[list[int], list[bool]]:
    """Where each heading "## Transcript" is, and whether something was said below it, before the next one."""
    starts = [match.start() for match in _HEADING.finditer(text)]
    return starts, [any(map(_is_said, text[start:end].splitlines())) for start, end in zip(starts, [*starts[1:], None])]


def _parts(text: str) -> tuple[str, str]:
    """What is above the transcript, and the transcript with its heading. It starts at the first such heading with
    something said below it: notes can have one too, and one between the lines must not hide those above it."""
    starts, said = _sections(text)
    start = starts[said.index(True) if True in said else -1] if starts else len(text)
    return text[:start], text[start:]


def is_unclear(text: str) -> bool:
    """Something was said above the transcript, or may have been said between two headings: any time there counts,
    however the line was edited."""
    starts, _said = _sections(text)
    return bool(starts and re.search(r"\d:\d\d", text[starts[0]:starts[-1]])) or any(map(_is_said, _parts(text)[0].splitlines()))


def load_meeting(cfg: Config, meeting_id: str, failed: FailedPieces | None = None) -> dict | None:
    """Parse a saved meeting file back into title, notes and transcript entries."""
    path = saved_path(cfg, meeting_id)
    if path is None:
        return None
    try:
        saved = _saved(path)
        text = _without_proof(path.read_text(encoding="utf-8"))
        when, _number = _began(meeting_id)
    except (OSError, ValueError):
        return None
    head, transcript = _parts(text)
    lines = head.strip().splitlines()
    at, own = _head(lines)
    title = title_apart(text)[0] or "Meeting"
    body = [line for i, line in enumerate(lines) if i != at and i not in own]
    # During the meeting a gap is added below the lines there are; in the finished file it is below the date.
    missing = [line.strip().strip("_") for line in [*(lines[i] for i in own), *transcript.splitlines()]
               if _GAP.fullmatch(line.strip())]
    failed = failed or failed_pieces(cfg)
    missing += failed.about(meeting_id, {match[3] for match in _PIECE.finditer(transcript)})
    entries = []
    for line in transcript.splitlines():
        if match := _LINE.match(line.strip()):
            entries.append({"clock": match[1], "who": match[2], "text": match[3]})
    return {"id": meeting_id, "title": title, "when": when.timestamp(),
            "notes": "\n".join(body).strip(), "missing": missing, "pieces": failed.count(meeting_id), "entries": entries,
            "path": str(path), "saved": saved}


_NAME_BAD = re.compile(r"[:*\[\]\r\n\t#_`<>]")


def check_speaker_name(name: object) -> str | None:
    """Error message for a speaker name that cannot be stored in the transcript format, else None."""
    if not isinstance(name, str) or not name.strip():
        return "Type a name."
    if len(name.strip()) > 40:
        return "Use at most 40 characters."
    if _NAME_BAD.search(name):
        return "Use letters, digits, spaces and simple punctuation only."
    return None


def _word(name: str) -> re.Pattern:
    return re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")


def rename_speaker(cfg: Config, meeting_id: str, old: str, new: str) -> str | None:
    """Rename a speaker in a saved meeting file (transcript and notes). Returns an error or None."""
    meeting = load_meeting(cfg, meeting_id)
    if meeting is None:
        return "Meeting not found."
    new = new.strip()
    if not any(entry["who"] == old for entry in meeting["entries"]):
        return f"No speaker called {old!r} in this meeting."
    path = Path(meeting["path"])
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        write_whole(path, renamed(text, old, new), instead_of=raw)
    except FileNotFoundError:
        return "Meeting not found."
    except FileChanged:
        return "The meeting's file was changed just now. Try again."
    return None


def renamed(text: str, old: str, new: str) -> str:
    """The text of a meeting file with a speaker renamed, in the transcript and the notes."""
    head, transcript = _parts(text)
    lines = []
    for line in transcript.splitlines():
        match = _LINE.match(line.strip())
        if match and match[2] == old:
            line = f"**[{match[1]}] {new}:** {match[3]}"
        elif (match := _PIECE.fullmatch(line.strip())) and match[2] == old:
            line = _MISSING.format(match[1], new, match[3])
        lines.append(line)
    lines_above = head.split("\n")
    own = _head(lines_above)[1]
    head = "\n".join(line if i in own else _in_notes(line, old, new) for i, line in enumerate(lines_above))
    return head + "\n".join(lines) + ("\n" if transcript.endswith("\n") else "")


def _in_notes(notes: str, old: str, new: str) -> str:
    if old in ("Me", "Others"):  # generic words: only the transcript labels are renamed
        return notes
    return _word(old).sub(lambda _m: new, notes)


# --- pieces that are tried again ---


def with_piece(text: str, piece: pieces.Piece, words: str) -> str | None:
    """The meeting file with these words of a piece instead of the line about it, or without that line if there are no
    words. None unless that line is in the transcript exactly once, and the proof that they were saved is not."""
    head, transcript = _parts(text)
    found = [match for match in _PIECE.finditer(transcript) if match[3] == piece.code]
    if len(found) != 1 or _WRITTEN.format(piece.code) in transcript:
        return None
    line_end = "\r\n" if "\r\n" in text else "\n"
    before, after = transcript[:found[0].start()], transcript[found[0].end():]
    if before.rpartition("\n")[2].strip():  # typed beside it
        before += line_end * 2
    if after.partition("\n")[0].strip():
        after = line_end * 2 + after
    line = f"**[{piece.clock}] {found[0][2]}:** {words}{line_end}" if words else ""
    return head + before + line + _WRITTEN.format(piece.code) + after


# --- notes that are written again ---


def is_transcribed(text: str) -> bool:
    return any(map(_is_said, _parts(text)[1].splitlines()))


def text_for_notes(text: str) -> str:
    """What the model gets of a meeting file: the same as at the end of the meeting."""
    head, transcript = _parts("\n".join(text.splitlines()))
    lines = head.strip().splitlines()
    gaps = [lines[i].strip().strip("_") for i in _head(lines)[1] if _GAP.fullmatch(lines[i].strip())]
    return "\n\n".join([*gaps, _without_codes(transcript.partition("\n")[2].strip())])


def _without_codes(transcript: str) -> str:
    """For the model: silence could be taken for an answer, but the codes say nothing."""
    return _without_proof(_PIECE.sub(r"[\1] \2: (not written down)", transcript))


def _without_proof(text: str) -> str:
    return re.sub(rf"\s*{_WRITTEN_CODE.pattern}", "", text)


def title_apart(text: str) -> tuple[str, list[str]]:
    """The title of a meeting file, or "" if it has none, and its other lines."""
    lines = [line.rstrip() for line in text.lstrip("\ufeff").strip().splitlines()]
    at = _head(_parts("\n".join(lines))[0].splitlines())[0]
    title = lines.pop(at).lstrip("# ") if at is not None else ""
    return title, "\n".join(lines).strip().splitlines()


def without_own_lines(notes: str) -> str:
    """Notes without lines that would be taken for the date or a gap, which the file has already."""
    lines = ["# title", *notes.splitlines()]
    own = _head(lines)[1]
    return "\n".join(line for i, line in enumerate(lines) if i and i not in own).strip()


def with_notes(text: str, title: str, body: str) -> str:
    """The meeting file with this title and these notes. Without a title it keeps the one it has. The date, the gaps
    and the transcript stay as they are, letter for letter."""
    line_end = "\r\n" if "\r\n" in text else "\n"
    head, transcript = _parts(text)
    lines = head.strip().splitlines()
    own = [lines[i].strip().strip("\ufeff") for i in _head(lines)[1]]
    notes = line_end.join(body.splitlines())
    title = title or title_apart(text)[0] or "Meeting"
    return (line_end * 2).join([f"# {title}", *own, notes, transcript])


class FileChanged(OSError):
    """The file is not what the new text was made from any more."""


def write_whole(path: Path, text: str, newline: str | None = None, instead_of: bytes | None = None,
                last_moment: Callable[[], contextlib.AbstractContextManager] = contextlib.nullcontext) -> None:
    """All of it or nothing: if this fails, the file stays as it was. That is also so if the power goes.
    `instead_of` is what the file held when `text` was made from it. That is looked at again right before every try:
    FileChanged if it holds something else by then, FileNotFoundError if it is gone.
    Every try, with that look at the file, is made inside `last_moment()`."""
    tmp = path.with_suffix(".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline=newline) as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        for attempt in range(20):
            try:
                with last_moment():
                    if instead_of is not None and path.read_bytes() != instead_of:
                        raise FileChanged(path.name)
                    tmp.replace(path)
                return
            except PermissionError:  # the window, a virus scanner or a back-up is just reading it
                if attempt == 19:
                    raise
                threading.Event().wait(0.1)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def meeting_context(meeting: dict, max_chars: int | None = None) -> str:
    """A meeting (as load_meeting returns it) as text for the model: notes, then the transcript.
    Past max_chars the end of the transcript is left out, and of notes that would take more than half."""
    notes = meeting["notes"] or "(no notes were written)"
    if max_chars is not None and len(notes) > max_chars // 2:
        notes = notes[:max(0, max_chars // 2)] + "\n[the rest of the notes was left out: too long]"
    gaps = list(meeting.get("missing", ()))
    if count := meeting.get("pieces"):
        gaps.append(f"{count} of the pieces of what was said {'is' if count == 1 else 'are'} not written down yet.")
    notes = f"<notes>\n{notes}\n</notes>\n" + "".join(gap + "\n" for gap in gaps)
    lines, size = [], len(notes)
    for entry in meeting["entries"]:
        line = f"[{entry['clock']}] {entry['who']}: {entry['text']}"
        size += len(line) + 1
        if max_chars is not None and size > max_chars - 200:
            lines.append("[the rest of the transcript was left out: too long]")
            break
        lines.append(line)
    return notes + "<transcript>\n" + ("\n".join(lines) or "(empty)") + "\n</transcript>"


class _ChosenMicrophone:
    """The microphone chosen in Settings, and the Windows default if that one does not open."""

    def __init__(self, chosen: Any, find_default: Callable[[], Any], on_instead: Callable[[Any, Exception], None]) -> None:
        """`chosen` is None if it is not connected. on_instead(default, why) is called once the default is recorded."""
        self._chosen, self._find_default, self._on_instead = chosen, find_default, on_instead

    @contextlib.contextmanager
    def recorder(self, **options) -> Iterator[Any]:
        with contextlib.ExitStack() as opened:
            try:
                if self._chosen is None:
                    raise RuntimeError("Not connected")
                recorder = opened.enter_context(self._chosen.recorder(**options))
            except Exception as exc:
                default = self._find_default()
                if self._chosen is not None and default.id == self._chosen.id:
                    raise
                recorder = opened.enter_context(default.recorder(**options))
                self._on_instead(default, exc)
            yield recorder


class MeetingRecorder:
    def __init__(self, cfg: Config, stt: Transcriber, brain: Brain,
                 on_done: Callable[[Path | None, str], None],
                 on_lost: Callable[[str], None] = lambda label: None,
                 on_instead: Callable[[str], None] = lambda name: None,
                 on_piece_lost: Callable[[], None] = lambda: None,
                 on_date: Callable[[float, float], None] = lambda date, running: None) -> None:
        """on_done(path, message) is called once the notes file is written (path None on failure).
        on_lost(label) is called when "Me" or "Others" stops being recorded before the end. The other goes on.
        on_instead(name) is called when this microphone is recorded because the one chosen in Settings can't be.
        on_piece_lost() is called the first time that a piece could not be written down, nor its sound be kept.
        on_date(date, running) is called before a piece is kept under this date: when it began, by both clocks."""
        self._cfg, self._stt, self._brain, self._on_done, self._on_lost = cfg, stt, brain, on_done, on_lost
        self._on_instead, self._on_piece_lost, self._on_date = on_instead, on_piece_lost, on_date
        self.instead = ""  # name of the microphone that is recorded instead of the chosen one
        self.lost: dict[str, float] = {}  # "Me" or "Others" -> since when it is not recorded (epoch seconds)
        self._file_lock = threading.Lock()  # for adding to the file while the meeting goes on
        self._stop = threading.Event()
        self._chunks: queue.Queue[tuple[Moment, str, np.ndarray] | None] = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._finisher: threading.Thread | None = None
        self._echo = EchoFilter(_QUIET) if cfg.meeting_mute_echo else None
        self.entries: list[tuple[Moment, str, str]] = []  # (when, who, text); append-only
        self.failed: list[tuple[Moment, str, str]] = []  # (when, side, code) of pieces that were not written down
        self.lost_pieces = 0  # how many of those have no sound on disk
        # Names the user gave to labels ("Speaker 1" -> "Dana"). Entries keep the raw label, so
        # later chunks from the same voice get the name too.
        self.aliases: dict[str, str] = {}
        self.notes = ""  # rolling summary while recording, final notes afterwards
        self.status = "recording"  # recording | writing
        self.started = datetime.now()
        self._started_at = time.monotonic()
        folder = notes_folder(cfg)
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / f"{self.started:%Y-%m-%d %H%M}{_SUFFIX}"  # start() takes another name if this is taken

    @property
    def id(self) -> str:
        return self.path.name

    @property
    def seconds(self) -> float:
        """How long it goes on already, whatever happens to the PC's clock."""
        return time.monotonic() - self._started_at

    def snapshot(self) -> dict:
        """The meeting so far, shaped like load_meeting()'s result."""
        title, notes = split_notes(self.notes)
        entries = [{"clock": f"{datetime.fromtimestamp(when.shown):%H:%M:%S}", "who": self.display(who), "text": text}
                   for when, who, text in sorted(self.entries)]
        return {"id": self.id, "title": title or "Meeting in progress", "when": self.started.timestamp(),
                "notes": notes, "missing": [*self.missing, *([lost_pieces(self.lost_pieces)] if self.lost_pieces else [])],
                "pieces": self.kept_pieces, "entries": entries, "path": str(self.path)}

    def start(self) -> None:
        import soundcard as sc  # imported here: it initialises COM for the importing thread

        devices = {}
        for label, find in (("Me", lambda: self._microphone(sc)),
                            ("Others", lambda: sc.get_microphone(sc.default_speaker().id, include_loopback=True))):
            try:
                devices[label] = find()
            except Exception:
                log.exception("No device to record %s", label)
                devices[label] = None  # its thread reports it
        if all(device is None for device in devices.values()):
            raise RuntimeError("No microphone and no speakers")
        taken: set[str] = set()  # by sounds of a meeting whose file was moved away: they are not about this one
        with contextlib.suppress(OSError):
            taken = {piece.meeting for piece in pieces.kept()}
        self.path, file = _new_file(self.path.parent, self.started, taken)
        try:
            with file:
                file.write(f"# Meeting in progress\n\n_{self.started:%Y-%m-%d %H:%M}_\n\n## Transcript\n\n")
        except OSError:
            self.path.unlink(missing_ok=True)  # else an empty meeting would be listed
            raise
        for label, device in devices.items():
            thread = threading.Thread(target=self._capture, args=(device, label), daemon=True)
            thread.start()
            self._threads.append(thread)
        self._finisher = threading.Thread(target=self._transcribe_and_finish, daemon=True)
        self._finisher.start()
        if self._cfg.claude_enabled:
            threading.Thread(target=self._summarise_live, daemon=True).start()
        log.info("Meeting recording started: %s", self.path)

    def _microphone(self, sc) -> Any:
        """The one chosen in Settings, found like dictation finds it, or the Windows default."""
        wanted, chosen = plain_name(self._cfg.microphone), None
        if not wanted:
            return sc.default_microphone()
        # Not the library's own search: it minds capitals, guesses, and takes the last of two with the same name.
        try:
            devices = sc.all_microphones()
        except Exception:  # Windows is just changing its devices
            log.exception("Could not list the microphones")
            devices = []
        for device in devices:
            with contextlib.suppress(Exception):  # it was disconnected just now, so its name can't be read
                if wanted in plain_name(device.name):
                    chosen = device
                    break
        if chosen is None:
            sc.default_microphone()  # fails if there is none: then nothing can be recorded instead
        return _ChosenMicrophone(chosen, sc.default_microphone, self._other_microphone)

    def stop(self, wait: bool = False) -> None:
        self.status = "writing"
        self._stop.set()
        if wait and self._finisher:
            self._finisher.join()

    # --- capture ---

    def _capture(self, device, label: str) -> None:
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        echo = self._echo
        blocks: list[Heard] = []
        rest = 0  # quiet blocks at the end

        def emit(keep: int = 0) -> None:
            """Pass on all but the last `keep` blocks. They start the next chunk."""
            nonlocal blocks
            chunk, blocks = blocks[:len(blocks) - keep], blocks[len(blocks) - keep:]
            samples = np.concatenate([block.sound for block in chunk])
            loud = np.abs(samples).reshape(len(chunk), -1).max(axis=1) >= _QUIET
            # What may be from the speakers counts only at most 3 blocks from what clearly is not.
            beside = np.convolve([block.clear for block in chunk], np.ones(7))[3:-3] > 0
            counts = beside | np.array([block.own for block in chunk])
            # Skip chunks with under a second of sound, or with only clicks: Whisper invents text for near-silence.
            # A soft word is hardly longer than a click, unless its softer parts are measured too.
            speech = speech_frames(samples, _QUIET / 2).reshape(len(chunk), -1).any(axis=1)
            if (loud & counts).sum() >= 3 and (speech & counts).any():
                samples = (np.clip(samples, -1, 1) * 32767).astype(np.int16)
                self._chunks.put((chunk[0].start, label, samples))

        def add(block: Heard) -> None:
            nonlocal rest
            quiet = float(np.abs(block.sound).max()) < _QUIET
            if quiet and not blocks:
                return  # do not start a chunk with silence
            blocks.append(block)
            rest = rest + 1 if quiet else 0
            if not any(block.own for block in blocks):
                if rest >= _DOUBT:
                    blocks.clear()
                elif len(blocks) > 2 * _DOUBT:
                    blocks.pop(0)  # an answer is sure long before that
            elif len(blocks) * _BLOCK >= _MIN_CHUNK and quiet:
                emit()
            elif len(blocks) * _BLOCK >= _MAX_CHUNK:
                emit(keep=_KEPT_BACK)

        def finish(wait: bool) -> None:
            """Whatever ended the recording, pass on what was heard."""
            if echo and label == "Others":
                echo.speakers_gone()
            elif echo:
                for part in echo.rest(wait):
                    add(part)
            if blocks:
                emit()

        try:
            if device is None:
                raise RuntimeError("No device")
            with device.recorder(samplerate=SAMPLE_RATE, channels=1) as recorder:
                while not self._stop.is_set():
                    block = recorder.record(numframes=_BLOCK)[:, 0]
                    now = time.monotonic()
                    start = Moment(now - _BLOCK / SAMPLE_RATE, time.time() - _BLOCK / SAMPLE_RATE)
                    if echo and label == "Me":
                        # The microphone hears the speakers too. Without this, everything the other side says would be
                        # transcribed twice.
                        for part in echo.microphone(now, start, block):
                            add(part)
                        continue
                    if echo:
                        echo.speakers(now, block)
                    add(Heard(start, block))
            finish(wait=True)
        except Exception as exc:
            try:
                finish(wait=self._stop.is_set())
            finally:
                if not self._stop.is_set():  # else nothing more was wanted
                    self._side_lost(label)
                log.error("Meeting capture failed for %s", label, exc_info=exc)  # last: the disk may be slow

    def _other_microphone(self, device: Any, why: Exception) -> None:
        try:
            self.instead = " ".join(device.name.split()) or "the Windows default"
        except Exception:
            log.exception("Could not read the name of the microphone")
            self.instead = "the Windows default"

        def tell() -> None:
            self._tell(self._on_instead, self.instead, _INSTEAD.format(self.instead))
            log.warning("The microphone chosen in Settings could not be used: %s", why)

        # Not on this thread, which has to take the sound. The end of the meeting waits for it.
        thread = threading.Thread(target=tell, daemon=True)
        thread.start()
        self._threads.append(thread)

    def _side_lost(self, label: str) -> None:
        self.lost[label] = when = time.time()
        self._tell(self._on_lost, label, self._gap(label, when))

    def _tell(self, callback: Callable[[str], None], what: str, sentence: str) -> None:
        try:
            callback(what)  # first: the disk may be slow
        except Exception:
            log.exception("Could not tell what is not recorded")
        try:
            self._append(f"_{sentence}_")
        except Exception:  # everything is written again at the end
            log.exception("Could not add to the meeting file")

    @staticmethod
    def _gap(label: str, when: float) -> str:
        return _GAPS[label].format(f"{datetime.fromtimestamp(when):%H:%M:%S}")

    @property
    def missing(self) -> list[str]:
        """What is not in this meeting, or not as chosen, in the owner's words."""
        return [*([_INSTEAD.format(self.instead)] if self.instead else []),
                *(self._gap(label, when) for label, when in list(self.lost.items()))]

    def _append(self, text: str, on_disk: bool = False) -> None:
        """Saved as we go, in case of a crash. `on_disk`: also in case the power goes."""
        with self._file_lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(text + "\n\n")
            if on_disk:
                fh.flush()
                os.fsync(fh.fileno())

    # --- transcription and notes ---

    def display(self, label: str) -> str:
        return self.aliases.get(label, label)

    def rename(self, old: str, new: str) -> str | None:
        """Rename the speaker shown as `old`. Returns an error message or None."""
        if self.status != "recording":
            return "The notes are being written. Rename the speaker once they are saved."
        raw = {who for _when, who, _text in self.entries if self.display(who) == old}
        if not raw:
            return f"No speaker called {old!r} in this meeting."
        for label in raw:
            self.aliases[label] = new.strip()
        return None

    def _line(self, when: Moment, label: str, text: str) -> str:
        return f"**[{datetime.fromtimestamp(when.shown):%H:%M:%S}] {self.display(label)}:** {text}"

    def _transcript(self) -> str:
        lines = [*((when, self._line(when, who, text)) for when, who, text in self.entries),
                 *((when, self._missing_line(when, side, code)) for when, side, code in self.failed)]
        return "\n\n".join(line for _when, line in sorted(lines))

    def _missing_line(self, when: Moment, side: str, code: str) -> str:
        return _MISSING.format(f"{datetime.fromtimestamp(when.shown):%H:%M:%S}", self.display(side), code)

    @property
    def kept_pieces(self) -> int:
        """How many pieces can be tried again."""
        return len(self.failed) - self.lost_pieces

    def _for_notes(self) -> str:
        """The transcript, after what is missing from it: else silence could be taken for an answer."""
        return "\n\n".join([*self.missing, _without_codes(self._transcript())])

    def _transcribe_and_finish(self) -> None:
        """Whatever goes wrong, the app must hear that the meeting is over: it can start no other until then."""
        try:
            path, message = self._write_up()
        except Exception:
            log.exception("Could not finish the meeting")
            path, message = None, "The meeting could not be saved"
            try:
                path, message = self._rescue()
            except Exception:
                log.exception("Could not save the transcript")
            self.status = "writing"
            self._stop.set()  # nobody could stop the recording once the app thinks it is over
            for thread in self._threads:
                thread.join(5.0)
        self._on_done(path, message)

    def _rescue(self) -> tuple[Path | None, str]:
        """Save at least what was said. The file existing does not prove that it is in there."""
        if not self.entries and not self.failed:
            return None, "Something went wrong with the meeting"
        head = "\n\n".join([f"# Meeting\n\n_{self.started:%Y-%m-%d %H:%M}_", *(f"_{gap}_" for gap in self.missing)])
        text = f"{head}\n\n## Transcript\n\n{self._transcript()}\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_whole(self.path, text)
            return self.path, "The notes failed, but the transcript is saved"
        except OSError:
            log.exception("Could not save the transcript in %s", self.path.parent)
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            path, file = _new_file(DATA_DIR, self.started)
            try:
                with file:
                    file.write(text)
            except OSError:
                log.exception("Could not save the whole transcript in %s", DATA_DIR)
                if path.stat().st_size:
                    return None, f"The meeting could not be saved whole. The first part of the transcript is in {path}"
                path.unlink()
                raise
            return None, f"The notes folder can't be written. The transcript is in {path}"
        except OSError:
            log.exception("Could not save the transcript in %s", DATA_DIR)
        return None, "The meeting could not be saved. Is the disk full?"

    def _write_up(self) -> tuple[Path | None, str]:
        def feed_end() -> None:
            for thread in self._threads:
                thread.join()
            self._chunks.put(None)

        threading.Thread(target=feed_end, daemon=True).start()
        speakers = self._speaker_tracker()
        while (item := self._chunks.get()) is not None:
            when, label, samples = item
            try:
                text = self._stt.transcribe_meeting(samples)
            except SpeechError as exc:
                log.error("Meeting chunk not written down: %s", exc.detail)
                self._keep(when, label, samples)
                continue
            except Exception:
                log.exception("Meeting chunk not written down")
                self._keep(when, label, samples)
                continue
            if without_phantoms(text):
                if speakers is not None and label == "Others":
                    try:
                        label = speakers.label(samples) or label
                    except Exception:
                        log.exception("Speaker labelling failed; keeping \"Others\"")
                self.entries.append((when, label, text))
                try:
                    self._append(self._line(when, label, text))
                except OSError:  # everything is written again at the end
                    log.exception("Could not add to the meeting file")
        if speakers is not None:
            self._merge_speakers(speakers)
        return self._finish()

    def _keep(self, when: Moment, side: str, samples: np.ndarray) -> None:
        """The speech engine failed on this piece. The line about it is saved first: after a crash in between, the
        file says that something is missing."""
        self._on_date(when.shown, when.at)
        code = pieces.code_for(when.shown, side)
        self.failed.append((when, side, code))
        try:
            self._append(self._missing_line(when, side, code), on_disk=True)
        except OSError:  # everything is written again at the end
            log.exception("Could not add to the meeting file")
        try:
            pieces.save(samples, code, self.id)
        except Exception:
            self.lost_pieces += 1
            if self.lost_pieces == 1:
                with contextlib.suppress(Exception):
                    self._on_piece_lost()
            log.exception("Could not keep the sound of a failed piece")  # last: the disk may be slow

    def _speaker_tracker(self):
        """A tracker that tells the voices coming through the speakers apart, or None."""
        if not self._cfg.meeting_speakers:
            return None
        try:
            from .diarize import SpeakerTracker

            return SpeakerTracker()  # downloads its 40 MB model the first time
        except Exception:
            log.exception("Speaker labels are unavailable; the other side stays \"Others\"")
            return None

    def _merge_speakers(self, speakers) -> None:
        """Early chunks can split one voice in two; merge those, then number speakers in order of appearance."""
        try:
            renames = speakers.merge_similar()
        except Exception:
            log.exception("Merging similar speakers failed")
            renames = {}
        order: dict[str, str] = {}
        final: dict[str, str] = {}  # raw label -> label after merging and renumbering
        self.entries.sort()
        for i, (when, raw, text) in enumerate(self.entries):
            who = renames.get(raw, raw)
            if who.startswith("Speaker "):
                who = order.setdefault(who, f"Speaker {len(order) + 1}")
            final[raw] = who
            self.entries[i] = (when, who, text)
        # Carry the user's names over; a merged voice keeps the name of the speaker it merged into.
        aliases: dict[str, str] = {}
        for raw in sorted(final, key=lambda r: renames.get(r, r) != r):
            if raw in self.aliases:
                aliases.setdefault(final[raw], self.aliases[raw])
        self.aliases = aliases

    def _summarise_live(self) -> None:
        """Refresh the rolling summary whenever enough new speech has arrived."""
        summarised = 0
        while not self._stop.wait(_SUMMARY_EVERY):
            if len(self.entries) == summarised:
                continue
            summarised = len(self.entries)
            notes = self._brain.meeting_notes(self._for_notes(), in_progress=True)
            if notes and not self._stop.is_set():
                self.notes = notes

    def _finish(self) -> tuple[Path | None, str]:
        if not self.entries and not self.failed:
            self.path.unlink(missing_ok=True)
            return None, " ".join(["Meeting ended: no speech was captured" + "." * bool(self.missing), *self.missing])
        transcript = self._transcript()
        minutes = max(1, round(self.seconds / 60))
        title, body, message = "", "", "Meeting notes are ready"
        if not self.entries:
            message = "Meeting saved, but nothing could be written down"
        elif self._cfg.claude_enabled:
            notes = self._brain.meeting_notes(self._for_notes())
            if notes is None:
                message = f"Transcript saved, but the notes failed: {self._brain.last_error}"
                notes = self.notes  # fall back to the last rolling summary, if there was one
            title, body = split_notes(notes or "")
            self.notes = notes or ""
        else:
            message = "Meeting transcript saved"
        parts = [f"# {title or 'Meeting'}", f"_{self.started:%Y-%m-%d %H:%M} · {minutes} min_",
                 *(f"_{gap}_" for gap in self.missing)]
        if body:
            parts.append(body)
        parts.append("## Transcript\n\n" + transcript)
        write_whole(self.path, "\n\n".join(parts) + "\n")
        log.info("Meeting finished: %d segments, %s", len(self.entries), self.path)
        return self.path, ". ".join([message, *self._about_pieces()])

    def _about_pieces(self) -> list[str]:
        """For the message at the end."""
        kept, said = self.kept_pieces, []
        if kept:
            said.append(f"{kept} {'piece is' if kept == 1 else 'pieces are'} missing. Open the meeting to try "
                        f"{'it' if kept == 1 else 'them'} again")
        if self.lost_pieces:
            said.append(lost_pieces(self.lost_pieces).rstrip("."))
        return said
