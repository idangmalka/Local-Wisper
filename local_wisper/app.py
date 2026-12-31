"""The background app: pill, tray icon, hotkey, and the record > transcribe > clean up > paste pipeline."""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import numpy as np
import pystray
from PIL import Image, ImageDraw

from . import clipboard, context, dictionary, keys, lmstudio, old_data, sounds, unfinished
from .audio import SAMPLE_RATE, Recorder, is_silent
from .brain import Brain
from .config import DATA_DIR, HISTORY_FILE, LOG_FILE, PROJECT_DIR, Config
from .deliver import Deliverer, Outcome
from .detect import Call, MeetingDetector
from .hub import Hub
from .live import LiveTranscript
from .meeting import MeetingRecorder, notes_folder
from .overlay import Overlay
from .saved_meetings import Busy, SavedMeetings
from .stt import Closing, SpeechError, Transcriber

log = logging.getLogger(__name__)

MIN_SECONDS = 0.35
TAP_SECONDS = 0.3  # a hotkey press shorter than this is a tap, not a hold
DOUBLE_TAP_GAP = 0.4  # a second tap within this time after the first locks dictation on (hands-free)
MEANT_SECONDS = 1.0  # say "nothing heard" only after holding this long: shorter ones are mostly accidents
QUIT_WAIT = 15.0  # on quit, how long dictations already spoken may take to be pasted; the rest are kept for later
DELIVERY_STOP_WAIT = 8.0  # ...and how long one that is being typed may take to stop
FORGET_WAIT = 1.0  # how long another program may keep a recording open before "Forget" says it could not delete it
MAX_CLIPBOARD_CHARS = 50_000
MAX_SELECTION_CHARS = 20_000
_COLORS = {"idle": "#8a8f98", "recording": "#e5484d", "working": "#f5a524", "error": "#7d1d20"}


def _icon(state: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((6, 6, 58, 58), fill=_COLORS[state])
    draw.rounded_rectangle((26, 16, 38, 38), radius=6, fill="white")  # microphone
    draw.arc((20, 24, 44, 46), start=0, end=180, fill="white", width=3)
    draw.line((32, 46, 32, 52), fill="white", width=3)
    return img


@dataclass
class Job:
    """One finished recording on its way to the cursor."""

    id: int
    samples: np.ndarray
    ask: bool
    live: LiveTranscript
    pressed_in: context.ForegroundApp | None  # the app in front when recording started: its selection is edited
    target: context.ForegroundApp | None  # the app in front at release: it gets the text
    held: float  # seconds from press to release
    released_at: float  # monotonic
    recorded_at: float  # monotonic, when the last sound had arrived
    made_at: float  # seconds since 1970, to keep recordings in order across a restart
    fresh: bool = True  # failed since the last dictation that worked: the pill's Retry means these
    file: Path | None = None  # its sound file, from the moment it failed. Perhaps only a part of it is on disk...
    saved: bool = False  # ...unless this says that all of it is
    retried: bool = False
    delivering: bool = False  # its text is on its way to the cursor
    uncertain: bool = False  # part of its text may have arrived: only tried again when asked for explicitly
    settled: bool = False  # pasted, left on the clipboard, or nothing worth keeping, or forgotten: the sound can go


class App:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.recorder = Recorder(keep_open=cfg.keep_mic_open, device=cfg.microphone)
        self.stt = Transcriber(cfg)
        self.brain = Brain(cfg)
        self.meeting_brain = Brain(cfg)  # separate instance: meeting summaries run alongside dictation
        self.deliverer = Deliverer(cfg.restore_clipboard)
        self.overlay = Overlay(cfg.overlay, lambda: self.recorder.level, self._on_action)
        self.hub = Hub(self)
        self.jobs: queue.Queue[Job] = queue.Queue()
        self._busy = 0  # recordings released but not yet pasted
        self._quitting = False  # sooner than _closing: what was said is still being pasted
        self._offline = ""  # why the last dictation went without the language model, which the pill has said
        self._failed: list[Job] = []  # recordings that could not be transcribed, kept until they are or are forgotten
        self._pending: list[Job] = []  # released recordings that have not ended yet, wherever they are
        self._disk = threading.Lock()  # held while a recording is saved or deleted. Taken after _lock, if both
        self._closing = False
        self._over = threading.Event()  # set by Quit: nothing old is deleted after it
        self._looked = threading.Event()  # what was too old at the start is gone
        self._clock = old_data.Clock(HISTORY_FILE)
        self.meeting: MeetingRecorder | None = None  # set from start until the notes are written
        self.last_meeting_id = ""
        self.saved_meetings = SavedMeetings(cfg, self._notes_written_again, self.stt, self._before_pieces)
        self.detector = MeetingDetector(self._call_started, self._call_ended, self._meeting_recording) \
            if cfg.meeting_auto_detect else None
        self._offered_call: Call | None = None  # detected call the pill is offering to take notes for
        self._restarting = False  # another copy is starting: a meeting begun now would be stopped at once
        self._auto_call: Call | None = None  # call whose recording was started from the offer
        self.last_text = ""
        self._lock = threading.RLock()  # guards everything about the current recording, and _busy
        self._meeting_lock = threading.RLock()  # opening the sound devices takes a while: dictation must not wait
        self._recording_id = 0  # bumped per recording; 0 while not recording
        self._next_id = 0
        self._live: LiveTranscript | None = None
        self._pressed_in: context.ForegroundApp | None = None
        self._mic_errors: dict[int, str] = {}  # recording id -> what went wrong with the microphone
        self._manual = False  # hands-free: started from the pill or locked on by a double tap
        self._asked = False  # the ask modifier joined the current recording
        self._swallow_release = False
        self._pressed_at = 0.0  # monotonic time the hotkey went down for the current recording
        self._tap_until = 0.0  # a quick tap was released: a second press before this locks recording on
        self._tap_ask = False
        self._tray_wanted: queue.SimpleQueue[str] = queue.SimpleQueue()
        self.hotkey = keys.PushToTalk(cfg.dictate_hotkey, cfg.ask_modifier,
                                      self._on_start, self._on_stop, self._on_ask)
        hint = f"hold {cfg.dictate_hotkey} to dictate (double-tap: hands-free)"
        if cfg.ask_modifier:
            hint += f", add {cfg.ask_modifier} to ask"
        self.tray = pystray.Icon(
            "local-wisper", _icon("idle"), f"Local Wisper: {hint}",
            menu=pystray.Menu(
                pystray.MenuItem(hint, None, enabled=False),
                pystray.MenuItem("Open Local Wisper", lambda: self.hub.open(), default=True),
                pystray.MenuItem(lambda _: "Stop meeting and write notes" if self._meeting_recording()
                                 else "Start meeting notes", self._toggle_meeting),
                pystray.MenuItem("Open meeting notes folder", self._open_notes_folder),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Copy last result", self._copy_last),
                pystray.MenuItem(lambda _: f"Try failed recordings again ({len(self._failed)})",
                                 lambda: self._retry(everything=True), visible=lambda _: bool(self._failed)),
                pystray.MenuItem("Forget failed recordings", lambda: self._forget_failed(),
                                 visible=lambda _: bool(self._failed)),
                pystray.MenuItem("Reset pill position", lambda: self.overlay.reset_position()),
                pystray.MenuItem("Settings", lambda: self.hub.open("settings")),
                pystray.MenuItem("Open config.toml", lambda: os.startfile(PROJECT_DIR / "config.toml")),
                pystray.MenuItem("Open log", lambda: os.startfile(LOG_FILE)),
                pystray.MenuItem("Quit", self._quit),
            ),
        )

    # --- feedback ---
    #
    # What the pill shows follows from two facts, in this order: a recording is running, or released
    # recordings are being worked on (_busy). Only when neither is true does it show how the last one
    # ended. The overlay keeps errors and notices that arrive during a recording until it is over.

    def _tray_state(self, state: str) -> None:
        self._tray_wanted.put(state)

    def _tray_loop(self) -> None:
        """Icon changes go through the Windows shell, which can take half a second."""
        shown = ""
        while True:
            wanted = [self._tray_wanted.get()]
            while not self._tray_wanted.empty():
                wanted.append(self._tray_wanted.get())
            state = next((w for w in reversed(wanted) if w != "menu"), shown)
            if state != shown or "menu" in wanted:
                try:
                    if state != shown:
                        self.tray.icon = _icon(state)
                    self.tray.update_menu()
                    shown = state
                except Exception:
                    log.debug("Could not change the tray icon", exc_info=True)

    def _sound(self, name: str) -> None:
        if self.cfg.sounds:
            sounds.play(name, DATA_DIR / "sounds")

    def _notify(self, message: str) -> None:
        try:
            self.tray.notify(message, "Local Wisper")
        except Exception:  # notifications are best-effort
            log.debug("Tray notification failed", exc_info=True)

    def _show(self, result: str = "", *args, **kwargs) -> None:
        """Show how something ended: "done", "notice" or "error" with the overlay's arguments, or
        nothing. Work that is still going on comes first."""
        with self._lock:
            if result:
                getattr(self.overlay, result)(*args, **kwargs)
            if self._recording_id:
                return
            if self._busy:
                self.overlay.working()
                self._tray_state("working")
            else:
                self.overlay.idle()  # leaves a result that was just shown alone
                self._tray_state("idle")

    def _fail(self, message: str, retry: bool = False, **more) -> None:
        """`more` is what the pill gets besides: a `detail`, or `meeting=True`."""
        self._sound("error")
        self._show("error", message, retry=retry, **more)
        message = f"{message}, {more['detail']}" if "detail" in more else message
        log.error("Shown to the user: %s", message)  # after it: the disk may be slow
        if self.cfg.overlay == "off":  # on its own thread: Windows can take half a second, and a recording may start
            threading.Thread(target=self._notify, args=(message,), daemon=True).start()

    # --- starting and stopping a recording (hotkey thread or pill clicks) ---

    def _begin(self, manual: bool) -> None:
        self._pressed_at, self._tap_until = time.monotonic(), 0.0
        self._next_id += 1
        self._recording_id = recording = self._next_id
        self._manual, self._asked = manual, False
        self.overlay.arming(manual=manual)
        self.recorder.start(functools.partial(self._on_live, recording),
                            functools.partial(self._on_mic_error, recording))
        self.stt.wake()
        self.brain.warm()
        self._pressed_in = self._front_app()
        show_text = self.cfg.live_preview and self.cfg.overlay != "off"
        self._live = LiveTranscript(self.stt, self.recorder.snapshot,
                                    functools.partial(self._on_live_text, recording) if show_text else None)
        self._live.start()
        self._tray_state("recording")

    @staticmethod
    def _front_app() -> context.ForegroundApp | None:
        try:
            return context.foreground_app()
        except Exception:
            log.warning("Could not identify the app in front", exc_info=True)
            return None

    def _on_live(self, recording: int) -> None:
        """The microphone delivers sound (audio thread): now is the time to speak."""
        with self._lock:
            if self._recording_id != recording:
                return
            self.overlay.recording(manual=self._manual)
        threading.Thread(target=self._sound, args=("start",), daemon=True).start()

    def _on_live_text(self, recording: int, text: str) -> None:
        with self._lock:
            if self._recording_id == recording:
                self.overlay.set_text(text)

    def _on_mic_error(self, recording: int, message: str) -> None:
        """The microphone did not open, or stopped (audio thread). What was heard is still used."""
        with self._lock:
            self._mic_errors[recording] = message
            if self._recording_id != recording:
                return  # already released: the pipeline reports it
            self._end(self._asked, cancelled=False)

    def _end(self, ask: bool, cancelled: bool) -> None:
        recording, self._recording_id = self._recording_id, 0
        self._manual = self._asked = False
        self._tap_until = 0.0
        released_at = time.monotonic()
        held = released_at - self._pressed_at
        live = self._live
        live.cancel()
        if cancelled or (held < MIN_SECONDS and recording not in self._mic_errors):
            self.recorder.cancel()
            self._show()
            return
        self._busy += 1
        pressed_in, target = self._pressed_in, self._front_app()

        def recorded(samples: np.ndarray) -> None:
            job = Job(recording, samples, ask, live, pressed_in, target, held, released_at, time.monotonic(),
                      self._clock.now() - held)
            with self._lock:
                closing = self._closing
                self._pending.append(job)
            if closing:  # too late to write it down now
                self._keep_on_disk([job])
            else:
                self.jobs.put(job)

        self.recorder.stop(recorded)
        self._show()
        self._sound("stop")

    def _on_start(self) -> None:
        with self._lock:
            if self._recording_id and not self._manual and time.monotonic() < self._tap_until:
                # Second tap of a double tap: keep recording hands-free until the hotkey is pressed again.
                self._manual, self._asked, self._tap_until = True, self._asked or self._tap_ask, 0.0
                self._swallow_release = True
                self.overlay.hands_free()
                self._sound("lock")
                log.info("Hands-free dictation on")
            elif self._recording_id:  # pressing the hotkey during a hands-free recording finishes it
                self._swallow_release = True
                self._end(self._asked, False)
            else:
                self._begin(manual=False)

    def _on_ask(self) -> None:
        """The ask modifier joined the hotkey."""
        with self._lock:
            if self._recording_id:
                self._asked = True
                self.overlay.set_ask()

    def _on_stop(self, ask: bool, cancelled: bool) -> None:
        with self._lock:
            if self._swallow_release:
                self._swallow_release = False
            elif self._recording_id and not self._manual:
                if not cancelled and time.monotonic() - self._pressed_at < TAP_SECONDS:
                    # A quick tap: keep listening briefly in case it is the first half of a double tap.
                    self._tap_until, self._tap_ask = time.monotonic() + DOUBLE_TAP_GAP, ask
                    threading.Timer(DOUBLE_TAP_GAP, self._tap_expired, args=(self._recording_id,)).start()
                else:
                    self._end(ask, cancelled)

    def _tap_expired(self, recording_id: int) -> None:
        """A single quick tap with no second one: drop it like any too-short recording."""
        with self._lock:
            if self._recording_id == recording_id and not self._manual and self._tap_until:
                self._end(self._tap_ask, cancelled=True)

    def _on_action(self, action: str) -> None:
        """A button on the pill was clicked."""
        with self._lock:
            if action == "dictate" and not self._recording_id:
                self._begin(manual=True)
            elif action in ("stop", "cancel") and self._recording_id and self._manual:
                self._end(self._asked, cancelled=action == "cancel")
            elif action == "retry":
                self._retry()
        slow = {"meeting": self._toggle_meeting, "open_meeting": self.hub.open, "stop_meeting": self.stop_meeting,
                "take_notes": self._take_notes}.get(action)
        if slow:  # opens sound devices or a window, so without the lock
            slow()
        elif action == "dismiss_offer":
            call, self._offered_call = self._offered_call, None
            if call:
                call.passed = True
            self.overlay.clear_offer()

    def _retry(self, everything: bool = False) -> None:
        """Transcribe failed recordings again, in the order they were made, and paste them where the cursor is
        now: those that failed since the last one that worked, or all of them."""
        with self._lock:
            certain = [job for job in self._failed if not job.uncertain]
            jobs = self._failed if everything else [job for job in certain if job.fresh] or certain[-1:]
            self._failed = [job for job in self._failed if job not in jobs]
            app = self._front_app()
            for job in jobs:
                job.target = app
                job.pressed_in = app  # a request then edits what is selected there, not in a window left behind
                job.released_at = job.recorded_at = time.monotonic()
                job.retried, job.delivering, job.uncertain = True, False, False
                self._busy += 1
                self._pending.append(job)
                self.jobs.put(job)
            if jobs:
                self.overlay.forget_retry()  # it is answered; a new failure brings a new message
            self._show()
        self._tray_state("menu")

    def _forget_failed(self) -> None:
        with self._lock:
            jobs, self._failed = self._failed, []
            for job in jobs:
                job.settled = True
            self.overlay.forget_retry()
        left = []
        for job in jobs:
            with self._disk:  # the pipeline may be saving this very one
                if job.file and not unfinished.forget(job.file, wait=FORGET_WAIT):
                    left.append(job)
        if left:  # do not say it is gone while it is not
            with self._lock:
                for job in left:
                    job.settled = False
                self._failed = sorted([*self._failed, *left], key=lambda j: j.made_at)
            self._fail("Couldn't delete a recording. Try again")
        self._tray_state("menu")

    def _load_unfinished(self) -> None:
        """Recordings from before a restart, to be tried again from the tray menu."""
        for path, samples, ask, made_at in unfinished.load():
            with self._lock:
                self._next_id += 1
                live = LiveTranscript(self.stt, lambda: samples[:0])
                self._failed.append(Job(self._next_id, samples, ask, live, None, None, samples.size / SAMPLE_RATE,
                                        0.0, 0.0, made_at, fresh=False, uncertain=True, file=path, saved=True))

    def _stop_working(self) -> None:
        """On quit: nothing new is pasted, and what was not written down yet is kept for the next start."""
        with self._lock:
            self._closing = True
            delivering = [job for job in self._pending if job.delivering]
            self._keep_on_disk([*self._failed, *(job for job in self._pending if not job.delivering)])
        if delivering:  # half-typed text: stop there, and leave the rest on the clipboard
            self.deliverer.stop()
            deadline = time.monotonic() + DELIVERY_STOP_WAIT
            while self._pending and any(job in self._pending for job in delivering) and time.monotonic() < deadline:
                time.sleep(0.02)
            with self._lock:
                self._keep_on_disk(delivering)  # also one that failed just now; what arrived is settled

    def _keep_on_disk(self, jobs: list[Job]) -> None:
        for job in jobs:
            with self._disk:
                if not job.saved and not job.settled and not is_silent(job.samples):
                    try:
                        job.file = unfinished.file_for(job.ask, job.made_at)
                        unfinished.save(job.samples, job.ask, job.made_at)
                        job.saved = True
                        log.info("A failed recording is kept on disk")
                    except Exception:  # it stays in memory, and dictation goes on
                        log.exception("Could not keep a failed recording on disk")

    # --- pipeline (worker thread) ---

    def _prepare(self) -> None:
        """Get the speech engine ready, then keep an eye on it. Not on the worker: a dictation made meanwhile has
        its own, shorter limit."""
        try:
            self.stt.prepare()
            if self._failed:  # on its own thread: the watch below must not wait
                threading.Thread(target=self._tell_waiting, name="recordings waiting", daemon=True).start()
            else:
                self._show()
        except Closing:
            log.info("Quitting before the speech engine was ready")
        except SpeechError as exc:
            log.warning("Speech engine: %s", exc.detail)
            with self._lock:  # a dictation that met the same problem says so itself, and offers Retry
                told = self._busy or any(job.fresh for job in self._failed)
            if not told:
                self._fail(str(exc))
        except Exception:
            log.exception("Speech engine check failed")
        self.stt.watch()

    def _tell_waiting(self) -> None:
        self._looked.wait(10)  # else it could count what is being deleted
        if count := len(self._failed):
            self._show("notice", "info", "1 recording is waiting" if count == 1 else f"{count} recordings are waiting",
                       "right-click the tray icon", seconds=6)
        else:
            self._show()

    def _worker(self) -> None:
        threading.Thread(target=self._prepare, name="speech watch", daemon=True).start()
        while True:
            job = self.jobs.get()
            finish = functools.partial(self._show)
            try:
                finish = self._process(job)
            except Exception:
                log.exception("Pipeline failed")
                job.uncertain = job.delivering and not job.settled
                message = "Couldn't paste. It's in Copy last result" if job.uncertain else "Something went wrong"
                finish = functools.partial(self._fail, message, retry=not job.delivering)
            if not job.settled:  # before the pill says so; and once more those that could not be saved earlier
                self._keep_on_disk([job, *self._failed])
            else:
                with self._disk:  # quitting may be saving this very one
                    if job.file:
                        unfinished.forget_when_free(job.file)
            with self._lock:
                self._busy -= 1
                self._pending.remove(job)
                if job.settled:
                    if job.delivering:  # one worked, so the pill's Retry no longer means the older ones
                        for older in self._failed:
                            older.fresh = False
                else:
                    job.fresh = not job.uncertain
                    self._failed = sorted([*self._failed, job], key=lambda j: j.made_at)
                self._mic_errors.pop(job.id, None)
                try:
                    finish()  # still locked: a retry must not come between a failure and its message
                except Exception:
                    log.exception("Could not show the result")
            self._tray_state("menu")

    def _selection(self, app: context.ForegroundApp | None) -> str:
        """Text selected in the app the recording was made for, "" if none."""
        if app is None or not self.cfg.use_selection or not self.cfg.claude_enabled:
            return ""
        if not context.in_front(app):
            log.info("The window in front changed since recording started; not reading a selection")
            return ""
        return context.selected_text(app, MAX_SELECTION_CHARS)

    def _process(self, job: Job):
        """Take one recording to the cursor. Returns what to call to show how it ended, and sets job.settled
        unless the sound is still needed: then it can be tried again."""
        show = lambda *a, **k: functools.partial(self._show, *a, **k)  # noqa: E731
        if self._closing:
            return show()  # it is kept for the next start; read no selection and ask no model any more
        mic_error = self._mic_errors.get(job.id)
        if is_silent(job.samples):
            peak = int(np.abs(job.samples.astype(np.int32)).max(initial=0))
            log.info("Nothing heard; skipped (held %.1fs, %.1fs of audio, peak %d, microphone %s, first sound after %.2fs)",
                     job.held, job.samples.size / SAMPLE_RATE, peak, self.recorder.mic_name or "?",
                     self.recorder.open_seconds)
            job.settled = True
            if mic_error:
                return functools.partial(self._fail, mic_error)
            if job.held < MEANT_SECONDS:
                return show()
            self._sound("nothing")
            return show("notice", "nothing", "Didn't hear anything", self.recorder.mic_name, seconds=2.5)
        if job.ask:
            # A restore still pending from the last paste would change what is read here.
            self.deliverer.flush()
        # Read the selection now, right after release, before anything else can change it.
        selection = self._selection(job.pressed_in) if job.ask else ""
        if len(selection) > MAX_SELECTION_CHARS:
            return functools.partial(self._fail, "That selection is too long to edit", retry=True)
        app_name = job.target.name if job.target is not None and self.cfg.app_aware else ""

        started = time.monotonic()
        try:
            transcript = job.live.finish(job.samples, job.retried)
        except SpeechError as exc:
            log.error("Transcription failed: %s", exc.detail)
            return functools.partial(self._fail, str(exc), retry=True)
        except Exception:
            log.exception("Transcription failed")
            return functools.partial(self._fail, "Something went wrong", retry=True)
        heard = time.monotonic()
        if not transcript:
            job.settled = not job.retried  # one worth trying again is only thrown away when the user says so
            log.info("No words in %.1fs of audio; skipped", job.samples.size / SAMPLE_RATE)
            if job.held < MEANT_SECONDS:
                return show()
            self._sound("nothing")
            return show("notice", "nothing", "Didn't catch that")

        if self._closing:
            return show()
        if job.ask:
            result = self.brain.ask(transcript, self._clipboard_for_ask(), selection, app_name)
            if result is None:
                self.last_text = transcript  # "Copy last result" at least has the words
                return functools.partial(self._fail, self.brain.last_error or "No answer", retry=True)
        else:
            entries = dictionary.load()  # read every time, so edits apply without a restart
            result = self.brain.clean(transcript, app_name, entries["words"], entries["snippets"])
        cleaned = time.monotonic()

        with self._lock:
            if self._closing:
                return show()  # it was kept for the next start instead
            job.delivering = True
        self.last_text = result
        provider = self.brain.last_provider or "no model"
        self._remember(job.ask, provider, transcript, result)  # before pasting, so it is never lost
        outcome = self.deliverer.deliver(result, job.target, lambda: self.hotkey.held)
        job.uncertain = outcome.reason == "half"
        job.settled = outcome.reason not in ("failed", "half")  # else the sound is still needed
        done = time.monotonic()
        log.info("%s in %s: %.1fs audio, %.2fs from release to %s (recording %.2f, waiting %.2f, speech %.2f%s, "
                 "clean-up %.2f %s, paste %.2f), microphone ready after %.2fs",
                 "edit" if selection else "ask" if job.ask else "dictate", app_name or "unknown app",
                 job.samples.size / SAMPLE_RATE, done - job.released_at, outcome.how,
                 job.recorded_at - job.released_at, started - job.recorded_at, heard - started,
                 " already done" if job.live.reused else "", cleaned - heard, provider, done - cleaned,
                 self.recorder.open_seconds)
        if mic_error and job.settled:
            return show("notice", "info", "The microphone stopped", "pasted what was heard", seconds=4)
        return self._ending(outcome, self.brain.last_error)

    def _ending(self, outcome: Outcome, brain_error: str | None):
        if outcome.how == "copied":
            if outcome.reason == "failed":
                return functools.partial(self._fail, "Couldn't paste", retry=True)
            if outcome.reason == "half":
                return functools.partial(self._fail, "Only part was typed. It's all in Copy last result")
            why = {"window": "Copied", "admin": "Windows blocks pasting here", "keys": "Copied",
                   "partial": "The rest is copied"}.get(outcome.reason, "Copied")
            return functools.partial(self._show, "notice", "copied", why, "press Ctrl+V to paste", seconds=4)
        if outcome.how == "pasted" and not self.cfg.restore_clipboard:
            self.overlay.forget_copied()
        said, self._offline = self._offline, brain_error or ""
        key = brain_error in (lmstudio.NO_KEY, lmstudio.BAD_KEY)  # waiting does not help: say what to do
        if brain_error and (not said or key and said != brain_error):  # once per outage; the text is there either way
            if key:
                problem, advice = brain_error.split(". ")
                return functools.partial(self._show, "notice", "offline", f"Pasted without clean-up. {problem}", advice,
                                         seconds=6)
            return functools.partial(self._show, "notice", "offline", "Pasted without clean-up")
        return functools.partial(self._show, "done")

    def _clipboard_for_ask(self) -> str:
        if not self.cfg.ask_uses_clipboard or not self.cfg.claude_enabled:
            return ""
        try:
            text = clipboard.read_text()
        except clipboard.ClipboardError:
            log.warning("Could not read the clipboard; asking without it", exc_info=True)
            return ""
        if len(text) > MAX_CLIPBOARD_CHARS:
            log.warning("Clipboard is too long to send (%d chars); asking without it", len(text))
            return ""
        return text

    def _remember(self, ask: bool, provider: str, transcript: str, result: str) -> None:
        try:
            old_data.add_entry(HISTORY_FILE, {"time": datetime.fromtimestamp(self._clock.now()).isoformat(timespec="seconds"),
                                              "mode": "ask" if ask else "dictate", "model": provider,
                                              "heard": transcript, "pasted": result})
        except OSError:
            log.warning("Could not write the history", exc_info=True)

    # --- private data older than 90 days ---

    def _delete_old_data(self) -> None:
        """At the start, and then every hour that the PC is on: so also soon after it slept."""
        while True:
            self._delete_old()
            self._looked.set()
            if self._over.wait(old_data.LOOK_EVERY):
                return

    def _delete_old(self) -> None:
        before = self._clock.limit()
        if before is None:
            return

        def stop() -> bool:
            return self._over.is_set() or self._clock.jumped()

        for what, delete in (("history", functools.partial(old_data.delete_entries, HISTORY_FILE)),
                             ("failed recordings", self._delete_old_recordings),
                             ("failed pieces of meetings", self.saved_meetings.delete_old_pieces)):
            if stop():
                return
            try:
                if count := delete(before, stop):
                    log.info("Deleted after 90 days: %d of the %s", count, what)
            except Exception:
                log.exception("Could not delete what is too old of the %s", what)

    def _delete_old_recordings(self, before: float, stop: Callable[[], bool]) -> int:
        """All but those that are waiting to be tried again just now, or being tried."""
        files = old_data.files(unfinished.FOLDER, unfinished.NAME, before)  # first: one that fails after this isn't in it
        count = 0
        for job in list(self._failed):
            if job.made_at >= before or job.file and not unfinished.NAME.fullmatch(job.file.name):
                continue
            with self._lock:
                if stop():
                    return count
                if job not in self._failed:  # it is being tried again since just now
                    continue
                self._failed = [other for other in self._failed if other is not job]
                job.settled = True
                if not self._failed:
                    self.overlay.forget_retry()
            with self._disk:  # the pipeline may be saving this very one
                if job.file:  # if it is in use, the next look does it
                    unfinished.forget(job.file, stop=stop)
            count += 1
            files = [path for path in files if not job.file or path.stem != job.file.stem]
        if count:
            self._tray_state("menu")
        with self._lock:
            in_use = {(job.file or unfinished.file_for(job.ask, job.made_at)).stem
                      for job in [*self._pending, *self._failed]}
        # What the app does not offer: leftovers, damaged files, and what another program had open at the last look.
        for path in sorted({path.with_suffix(".wav") for path in files if path.stem not in in_use}):
            if stop():
                break
            count += unfinished.forget(path, stop=stop)
        return count

    # --- meeting notes ---

    def _meeting_recording(self) -> bool:
        return self.meeting is not None and self.meeting.status == "recording"

    def start_meeting(self) -> bool:
        with self._meeting_lock:
            if self.meeting is not None:
                return self._meeting_recording()
            if self._restarting:
                self._fail("Local Wisper is restarting. Try again in a moment")
                return False
            try:
                meeting = MeetingRecorder(self.cfg, self.stt, self.meeting_brain, self._meeting_done,
                                          self._meeting_side_lost, self._meeting_other_microphone, self._meeting_piece_lost,
                                          self._clock.check)
                meeting.start()
            except Exception:
                log.exception("Could not start meeting recording")
                self._fail("Couldn't start the meeting recording")
                return False
            self.meeting = meeting
            # With the lock: a side that failed already is told after this.
            self.overlay.set_meeting(time.monotonic())
            self._sound("start")
        self._tray_state("menu")
        return True

    def stop_meeting(self) -> None:
        with self._meeting_lock:
            if not self._meeting_recording():
                return
            self.meeting.stop()
        self.overlay.set_meeting(None, writing=True)
        self._tray_state("menu")

    def _toggle_meeting(self) -> None:
        if self._meeting_recording():
            self.stop_meeting()
        elif self.start_meeting():
            self.hub.open()

    def _meeting_done(self, path: Path | None, message: str) -> None:
        self.last_meeting_id = path.name if path else ""
        was_open = self.hub.is_open
        self.meeting = None
        self._auto_call = None
        self.overlay.set_meeting(None)
        self._tray_state("menu")
        self._notify(message)
        if path is not None and not was_open:
            self.hub.open(path.name)

    def _before_pieces(self) -> str:
        """What needs the speech engine before failed pieces of a meeting are tried again."""
        if self.meeting is not None:
            return "meeting"
        return "dictation" if self._recording_id or self._busy or self._quitting else ""

    def _notes_written_again(self, message: str) -> None:
        """Windows says it, unless a window has got to know it. One that was closed just now still counts as open."""
        ended = time.monotonic()
        while self.hub.is_open:
            if self.hub.asked_since(ended):
                return
            time.sleep(0.1)
        self._notify(message)

    def _meeting_side_lost(self, label: str) -> None:
        """The microphone ("Me") or the speakers are not recorded any more (the thread that recorded them)."""
        with self._meeting_lock:
            meeting = self.meeting
            if not self._meeting_recording():
                return
            nothing_left = len(meeting.lost) == 2
            if nothing_left:
                self._auto_call = None
                self.stop_meeting()
                self._fail("The recording stopped: no microphone or speakers")
            elif label == "Me":
                self.overlay.meeting_lost(self._beside_the_clock(meeting))
                self._fail("Your microphone isn't being recorded", meeting=True)
            else:
                self.overlay.meeting_lost(self._beside_the_clock(meeting))
                self._fail("The speakers aren't being recorded", meeting=True)
        if nothing_left and self.cfg.overlay != "off":  # the call may go on, so not only on the pill
            self._notify("Neither your microphone nor the speakers can be recorded, so the recording stopped. "
                         "Writing the notes now.")

    def _meeting_other_microphone(self, name: str) -> None:
        """This microphone is recorded, because the one chosen in Settings can't be."""
        with self._meeting_lock:
            if not self._meeting_recording() or "Me" in self.meeting.lost:  # that one is gone too, which was told
                return
            self.overlay.meeting_lost(self._beside_the_clock(self.meeting))
            self._fail(f"Recording {name}", detail="not the one you chose", meeting=True)

    def _meeting_piece_lost(self) -> None:
        """Told once in a meeting. The window says how many there are, and so does the message at the end."""
        self._fail("A piece of the meeting is lost", detail="its sound can't be saved", meeting=True)

    @staticmethod
    def _beside_the_clock(meeting: MeetingRecorder) -> str:
        if "Me" in meeting.lost:
            return "No microphone"
        if "Others" in meeting.lost:
            return "No speakers, other microphone" if meeting.instead else "No speakers"
        return "Other microphone"

    def _open_notes_folder(self) -> None:
        folder = notes_folder(self.cfg)
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(folder)

    # --- call detection (detector thread or pill clicks) ---

    def _call_started(self, call: Call) -> bool:
        """Offer to take notes. False if the last meeting's notes are being written: no other can start until then."""
        meeting = self.meeting
        if meeting is not None:
            return meeting.status == "recording"  # then this call is in it
        self._offered_call = call

        def ignored() -> None:
            call.passed = True

        self.overlay.offer(call.app, on_expired=ignored)
        self._sound("offer")
        return True

    def _take_notes(self) -> None:
        call, self._offered_call = self._offered_call, None
        self.overlay.clear_offer()
        with self._meeting_lock:  # if nothing can be recorded, the meeting may only end after this
            started = self.start_meeting()
            if started:
                self._auto_call = call
        if started:
            self.hub.open()

    def _call_ended(self, call: Call, over: bool) -> None:
        """`over` is False if another call app still uses the microphone: a recording goes on for that."""
        if self._offered_call is call:
            self._offered_call = None
            self.overlay.clear_offer()
        with self._meeting_lock:
            if not over or self._auto_call is None or not self._meeting_recording():
                return
            self._auto_call = None
            self.stop_meeting()
        self._notify(f"The {call.app} call ended, so the recording stopped. Writing the notes now.")

    # --- tray ---

    def _copy_last(self) -> None:
        if self.last_text:
            try:
                clipboard.write_text(self.last_text, private=False)
            except clipboard.ClipboardError:
                self._fail("The clipboard is busy. Try again")

    def _quit(self) -> None:
        self._quitting = True
        self._over.set()
        self.stt.stop_background()
        self.hotkey.stop()
        with self._lock:
            if self._recording_id:
                self._end(self._asked, cancelled=False)
        deadline = time.monotonic() + QUIT_WAIT
        while self._busy and time.monotonic() < deadline:  # paste what was already said
            time.sleep(0.05)
        self._stop_working()
        self.deliverer.flush()
        meeting = self.meeting
        if meeting is not None:  # do not lose a meeting in progress
            self.overlay.set_meeting(None, writing=True)
            meeting.stop(wait=True)
        self.saved_meetings.stop()
        self.recorder.close()
        self.tray.stop()
        self.overlay.quit()

    def save_and_restart(self, save: Callable[[], bool]) -> tuple[bool, str | None]:
        """Call save() and restart if it says that something changed. (changed, why the restart failed).
        Raises Busy, before saving, if a restart would lose something; until it is over nothing like that can start."""
        with self._meeting_lock:
            if self.meeting is not None:
                raise Busy("A meeting is being recorded. Stop the meeting first")
            if doing := self.saved_meetings.pause():
                raise Busy(f"{doing}. Wait until that is done")
            restarting = False
            try:
                if not save():
                    return False, None
                error = self.restart()
                restarting = error is None
                return True, error
            finally:
                if not restarting:
                    self.saved_meetings.resume()

    def restart(self) -> str | None:
        """Start a fresh copy (which waits for this one to exit) and quit. Returns an error, or None."""
        from .settings import spawn_replacement

        with self._meeting_lock:
            if self.meeting is not None:
                return "A meeting is being recorded. Stop the meeting first, then save again."
            if doing := self.saved_meetings.doing:
                return f"{doing}. Save again when that is done."
            try:
                spawn_replacement()
            except OSError as exc:
                log.exception("Could not restart")
                return f"Could not restart: {exc}"
            self._restarting = True
        log.info("Restarting to apply new settings")
        threading.Timer(0.5, self._quit).start()  # let the HTTP reply go out first
        return None

    def run(self) -> None:
        self.overlay.working("Getting ready")
        self._load_unfinished()
        self.saved_meetings.clear_up()
        self.tray.run_detached()
        threading.Thread(target=self._tray_loop, name="tray", daemon=True).start()
        self._tray_state("working")
        if self.cfg.sounds:
            threading.Thread(target=sounds.prepare, args=(DATA_DIR / "sounds",), daemon=True).start()
        self.hub.start()
        threading.Thread(target=self._worker, name="pipeline", daemon=True).start()
        self.brain.warm()
        if self.cfg.use_selection and self.cfg.claude_enabled:
            context.warm_up()
        self.hotkey.start()
        if self.detector is not None:
            self.detector.start()
        threading.Thread(target=self._delete_old_data, name="old data", daemon=True).start()
        log.info("Local Wisper running: dictate=%s ask=+%s model=%s language=%s clean-up=%s",
                 self.cfg.dictate_hotkey, self.cfg.ask_modifier, self.cfg.stt_model, self.cfg.language,
                 self.cfg.mac_model if self.cfg.claude_enabled else "off")
        self.overlay.run()  # main loop; returns on Quit


def already_running(wait: float = 0.0, name: str = "LocalWisperSingleInstance") -> bool:
    """True if another instance holds the app mutex (kept alive for this process's lifetime).

    With `wait`, keep trying for that many seconds: after a restart the old instance
    is still shutting down for a moment.
    """
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    global _mutex
    deadline = time.monotonic() + wait
    while True:
        _mutex = kernel32.CreateMutexW(None, False, name)
        if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
            return False
        kernel32.CloseHandle(_mutex)  # our handle would keep the mutex alive for the old instance
        _mutex = None
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.2)


_mutex = None
