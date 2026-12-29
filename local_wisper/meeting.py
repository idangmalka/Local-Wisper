"""Meeting notes: record the microphone ("Me") and system audio ("Others") separately,
transcribe in short chunks while the meeting runs, keep a rolling summary, and have
the language model write the final notes when it ends."""

from __future__ import annotations

import ctypes
import logging
import queue
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, TextIO

import numpy as np

from .audio import SAMPLE_RATE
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
_GAP = re.compile("|".join(re.escape(f"_{gap}_").replace(re.escape("{}"), r"\d\d:\d\d:\d\d") for gap in _GAPS.values()))
_DATE = re.compile(r"_\d{4}-\d\d-\d\d \d\d:\d\d( · \d+ min)?_")


def notes_folder(cfg: Config) -> Path:
    if cfg.meeting_folder:
        return Path(cfg.meeting_folder).expanduser()
    return Path.home() / "Documents" / "Meeting Notes"


def _new_file(folder: Path, started: datetime) -> tuple[Path, TextIO]:
    """A new file for a meeting, open for writing. No other file has its name, also if another meeting began in the same minute."""
    name, number = f"{started:%Y-%m-%d %H%M}", 1
    while True:
        path = folder / f"{name}{f' ({number})' if number > 1 else ''}{_SUFFIX}"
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


def _own_lines(head: list[str]) -> list[int]:
    """Which of the lines before the transcript the app wrote itself, right below the title: the date and the gaps.
    What looks like them further down is part of the notes."""
    filled = [i for i, line in enumerate(head) if line.strip()]
    own = []
    for i in filled[1:]:
        if not (_DATE.fullmatch(head[i].strip()) or _GAP.fullmatch(head[i].strip())):
            break
        own.append(i)
    return own


def _split_title(notes: str) -> tuple[str, str]:
    """The model starts the notes with a '# Title' line; separate it from the body."""
    first, _, rest = notes.strip().partition("\n")
    if first.startswith("# "):
        return first[2:].strip(), rest.strip()
    return "", notes.strip()


def list_meetings(cfg: Config) -> list[dict]:
    """Saved meetings, newest first."""
    meetings = []
    folder = notes_folder(cfg)
    if not folder.is_dir():
        return meetings
    found = []
    for path in folder.glob(f"*{_SUFFIX}"):
        try:
            found.append((*_began(path.name), path))
        except ValueError:
            continue
    for when, _number, path in sorted(found, reverse=True)[:300]:
        try:
            with path.open(encoding="utf-8") as fh:
                title = fh.readline().lstrip("# ").strip()
        except (OSError, ValueError):
            continue
        meetings.append({"id": path.name, "title": title or "Meeting", "when": when.timestamp()})
    return meetings


def load_meeting(cfg: Config, meeting_id: str) -> dict | None:
    """Parse a saved meeting file back into title, notes and transcript entries."""
    if not meeting_id.endswith(_SUFFIX) or Path(meeting_id).name != meeting_id:
        return None
    path = notes_folder(cfg) / meeting_id
    try:
        text = path.read_text(encoding="utf-8")
        when, _number = _began(meeting_id)
    except (OSError, ValueError):
        return None
    head, _, transcript = text.partition("## Transcript")
    lines = head.strip().splitlines()
    title = lines[0].lstrip("# ").strip() if lines else "Meeting"
    own = _own_lines(lines)
    body = [line for i, line in enumerate(lines) if i and i not in own]
    # During the meeting a gap is added below the lines there are; in the finished file it is below the date.
    missing = [line.strip().strip("_") for line in [*(lines[i] for i in own), *transcript.splitlines()]
               if _GAP.fullmatch(line.strip())]
    entries = []
    for line in transcript.splitlines():
        if match := _LINE.match(line.strip()):
            entries.append({"clock": match[1], "who": match[2], "text": match[3]})
    return {"id": meeting_id, "title": title, "when": when.timestamp(),
            "notes": "\n".join(body).strip(), "missing": missing, "entries": entries, "path": str(path)}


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
    text = path.read_text(encoding="utf-8")
    head, sep, transcript = text.partition("## Transcript")
    lines = []
    for line in transcript.splitlines():
        match = _LINE.match(line.strip())
        if match and match[2] == old:
            line = f"**[{match[1]}] {new}:** {match[3]}"
        lines.append(line)
    if old not in ("Me", "Others"):  # generic words: only the transcript labels are renamed
        lines_above = head.split("\n")
        own = _own_lines(lines_above)
        head = "\n".join(line if i in own else _word(old).sub(lambda _m: new, line)
                         for i, line in enumerate(lines_above))
    _write_whole(path, head + sep + "\n".join(lines) + ("\n" if text.endswith("\n") else ""))
    return None


def _write_whole(path: Path, text: str) -> None:
    """All of it or nothing: if this fails, the file stays as it was."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def meeting_context(meeting: dict, max_chars: int | None = None) -> str:
    """A meeting (as load_meeting returns it) as text for the model: notes, then the transcript.
    Past max_chars the end of the transcript is left out, and of notes that would take more than half."""
    notes = meeting["notes"] or "(no notes were written)"
    if max_chars is not None and len(notes) > max_chars // 2:
        notes = notes[:max(0, max_chars // 2)] + "\n[the rest of the notes was left out: too long]"
    notes = f"<notes>\n{notes}\n</notes>\n" + "".join(gap + "\n" for gap in meeting.get("missing", ()))
    lines, size = [], len(notes)
    for entry in meeting["entries"]:
        line = f"[{entry['clock']}] {entry['who']}: {entry['text']}"
        size += len(line) + 1
        if max_chars is not None and size > max_chars - 200:
            lines.append("[the rest of the transcript was left out: too long]")
            break
        lines.append(line)
    return notes + "<transcript>\n" + ("\n".join(lines) or "(empty)") + "\n</transcript>"


class MeetingRecorder:
    def __init__(self, cfg: Config, stt: Transcriber, brain: Brain,
                 on_done: Callable[[Path | None, str], None],
                 on_lost: Callable[[str], None] = lambda label: None) -> None:
        """on_done(path, message) is called once the notes file is written (path None on failure).
        on_lost(label) is called when "Me" or "Others" stops being recorded before the end. The other goes on."""
        self._cfg, self._stt, self._brain, self._on_done, self._on_lost = cfg, stt, brain, on_done, on_lost
        self.lost: dict[str, float] = {}  # "Me" or "Others" -> since when it is not recorded (epoch seconds)
        self._file_lock = threading.Lock()  # for adding to the file while the meeting goes on
        self._stop = threading.Event()
        self._chunks: queue.Queue[tuple[Moment, str, np.ndarray] | None] = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._finisher: threading.Thread | None = None
        self._echo = EchoFilter(_QUIET) if cfg.meeting_mute_echo else None
        self.entries: list[tuple[Moment, str, str]] = []  # (when, who, text); append-only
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
        title, notes = _split_title(self.notes)
        entries = [{"clock": f"{datetime.fromtimestamp(when.shown):%H:%M:%S}", "who": self.display(who), "text": text}
                   for when, who, text in sorted(self.entries)]
        return {"id": self.id, "title": title or "Meeting in progress", "when": self.started.timestamp(),
                "notes": notes, "missing": self.missing, "entries": entries, "path": str(self.path)}

    def start(self) -> None:
        import soundcard as sc  # imported here: it initialises COM for the importing thread

        devices = {}
        for label, find in (("Me", sc.default_microphone),
                            ("Others", lambda: sc.get_microphone(sc.default_speaker().id, include_loopback=True))):
            try:
                devices[label] = find()
            except Exception:
                log.exception("No device to record %s", label)
                devices[label] = None  # its thread reports it
        if all(device is None for device in devices.values()):
            raise RuntimeError("No microphone and no speakers")
        self.path, file = _new_file(self.path.parent, self.started)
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

    def _side_lost(self, label: str) -> None:
        self.lost[label] = when = time.time()
        try:
            self._on_lost(label)  # first: the disk may be slow
        except Exception:
            log.exception("Could not tell that a side is not recorded")
        try:
            self._append(f"_{self._gap(label, when)}_")
        except Exception:  # everything is written again at the end
            log.exception("Could not add to the meeting file")

    @staticmethod
    def _gap(label: str, when: float) -> str:
        return _GAPS[label].format(f"{datetime.fromtimestamp(when):%H:%M:%S}")

    @property
    def missing(self) -> list[str]:
        """What is not in this meeting, in the owner's words."""
        return [self._gap(label, when) for label, when in list(self.lost.items())]

    def _append(self, text: str) -> None:
        """Saved as we go, in case of a crash."""
        with self._file_lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(text + "\n\n")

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
        return "\n\n".join(self._line(*entry) for entry in sorted(self.entries))

    def _for_notes(self) -> str:
        """The transcript, after what is missing from it: else silence could be taken for an answer."""
        return "\n\n".join([*self.missing, self._transcript()])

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
        if not self.entries:
            return None, "Something went wrong with the meeting"
        head = "\n\n".join([f"# Meeting\n\n_{self.started:%Y-%m-%d %H:%M}_", *(f"_{gap}_" for gap in self.missing)])
        text = f"{head}\n\n## Transcript\n\n{self._transcript()}\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _write_whole(self.path, text)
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
                log.error("Meeting chunk lost: %s", exc.detail)
                continue
            except Exception:
                log.exception("Meeting chunk lost")
                continue
            if text and text.lower().strip(" .!") not in _PHANTOMS:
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
        if not self.entries:
            self.path.unlink(missing_ok=True)
            return None, " ".join(["Meeting ended: no speech was captured" + "." * bool(self.lost), *self.missing])
        transcript = self._transcript()
        minutes = max(1, round(self.seconds / 60))
        title, body, message = "", "", "Meeting notes are ready"
        if self._cfg.claude_enabled:
            notes = self._brain.meeting_notes(self._for_notes())
            if notes is None:
                message = f"Transcript saved, but the notes failed: {self._brain.last_error}"
                notes = self.notes  # fall back to the last rolling summary, if there was one
            title, body = _split_title(notes or "")
            self.notes = notes or ""
        else:
            message = "Meeting transcript saved"
        parts = [f"# {title or 'Meeting'}", f"_{self.started:%Y-%m-%d %H:%M} · {minutes} min_",
                 *(f"_{gap}_" for gap in self.missing)]
        if body:
            parts.append(body)
        parts.append("## Transcript\n\n" + transcript)
        _write_whole(self.path, "\n\n".join(parts) + "\n")
        log.info("Meeting finished: %d segments, %s", len(self.entries), self.path)
        return self.path, message
