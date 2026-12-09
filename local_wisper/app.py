"""The background app: overlay, tray icon, hotkey, and the record > transcribe > Claude > paste pipeline."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import queue
import threading
import time
import winsound
from datetime import datetime
from pathlib import Path

import numpy as np
import pyperclip
import pystray
from PIL import Image, ImageDraw

from . import keys
from .audio import SAMPLE_RATE, Recorder, is_silent
from .brain import Brain
from .config import HISTORY_FILE, LOG_FILE, PROJECT_DIR, Config
from .detect import Call, MeetingDetector
from .hub import Hub
from .meeting import MeetingRecorder, notes_folder
from .overlay import Overlay
from .stt import SpeechError, Transcriber

log = logging.getLogger(__name__)

MIN_SECONDS = 0.35
MAX_CLIPBOARD_CHARS = 50_000
PREVIEW_SECONDS = 28  # the live preview re-transcribes at most this much of the tail
_COLORS = {"idle": "#8a8f98", "recording": "#e5484d", "working": "#f5a524", "error": "#7d1d20"}


def _icon(state: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((6, 6, 58, 58), fill=_COLORS[state])
    draw.rounded_rectangle((26, 16, 38, 38), radius=6, fill="white")  # microphone
    draw.arc((20, 24, 44, 46), start=0, end=180, fill="white", width=3)
    draw.line((32, 46, 32, 52), fill="white", width=3)
    return img


class App:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.recorder = Recorder(keep_open=cfg.keep_mic_open)
        self.stt = Transcriber(cfg)
        self.brain = Brain(cfg)
        self.meeting_brain = Brain(cfg)  # separate instance: meeting summaries run alongside dictation
        self.overlay = Overlay(cfg.overlay, lambda: self.recorder.level, self._on_action)
        self.hub = Hub(self)
        self.jobs: queue.Queue[tuple[np.ndarray, bool]] = queue.Queue()
        self.meeting: MeetingRecorder | None = None  # set from start until the notes are written
        self.last_meeting_id = ""
        self.detector = MeetingDetector(self._call_started, self._call_ended) if cfg.meeting_auto_detect else None
        self._offered_call: Call | None = None  # detected call the pill is offering to take notes for
        self._auto_call: Call | None = None  # call whose recording was started from the offer
        self.last_text = ""
        self._lock = threading.RLock()  # guards starting/stopping recordings and meetings
        self._manual = False  # the current recording was started by clicking the pill
        self._swallow_release = False
        self._recording_id = 0  # bumped per recording; 0 while not recording
        self._next_id = 0
        self._warned_brain = False
        self.hotkey = keys.PushToTalk(cfg.dictate_hotkey, cfg.ask_modifier,
                                      self._on_start, self._on_stop, self.overlay.set_ask)
        hint = f"hold {cfg.dictate_hotkey} to dictate"
        if cfg.ask_modifier:
            hint += f", add {cfg.ask_modifier} to ask Claude"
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
                pystray.MenuItem("Open settings", lambda: os.startfile(PROJECT_DIR / "config.toml")),
                pystray.MenuItem("Open log", lambda: os.startfile(LOG_FILE)),
                pystray.MenuItem("Quit", self._quit),
            ),
        )

    # --- feedback ---

    def _tray_state(self, state: str) -> None:
        self.tray.icon = _icon(state)

    def _idle(self) -> None:
        self._tray_state("idle")
        self.overlay.idle()

    def _beep(self, freq: int, ms: int = 70) -> None:
        if self.cfg.sounds:
            threading.Thread(target=winsound.Beep, args=(freq, ms), daemon=True).start()

    def _notify(self, message: str) -> None:
        try:
            self.tray.notify(message, "Local Wisper")
        except Exception:  # notifications are best-effort
            log.debug("Tray notification failed", exc_info=True)

    def _fail(self, message: str) -> None:
        log.error(message)
        self._beep(300, 250)
        self._tray_state("error")
        self.overlay.error(message)
        self._notify(message)

    # --- starting and stopping a recording (hotkey thread or pill clicks) ---

    def _begin(self, manual: bool) -> None:
        try:
            self.recorder.start()
        except Exception as exc:
            self._fail(f"Microphone error: {exc}")
            return
        self._next_id += 1
        self._recording_id = self._next_id
        self._manual = manual
        self._tray_state("recording")
        self.overlay.recording(manual=manual)
        self._beep(880)
        if self.cfg.live_preview and self.cfg.overlay != "off":
            threading.Thread(target=self._preview, args=(self._recording_id,), daemon=True).start()

    def _end(self, ask: bool, cancelled: bool) -> None:
        self._recording_id = 0
        self._manual = False
        samples = self.recorder.stop()
        if cancelled or samples.size < MIN_SECONDS * SAMPLE_RATE:
            if self.jobs.empty():
                self._idle()
            return
        self._beep(660)
        self._tray_state("working")
        self.overlay.working("Asking Claude" if ask else "Transcribing")
        self.jobs.put((samples, ask))

    def _on_start(self) -> None:
        with self._lock:
            if self._recording_id:  # pressing the hotkey during a click-started recording finishes it
                self._swallow_release = True
                self._end(False, False)
            else:
                self._begin(manual=False)

    def _on_stop(self, ask: bool, cancelled: bool) -> None:
        with self._lock:
            if self._swallow_release:
                self._swallow_release = False
            elif self._recording_id and not self._manual:
                self._end(ask, cancelled)

    def _on_action(self, action: str) -> None:
        """A button on the pill was clicked."""
        with self._lock:
            if action == "dictate" and not self._recording_id:
                self._begin(manual=True)
            elif action in ("stop", "cancel") and self._recording_id and self._manual:
                self._end(False, cancelled=action == "cancel")
            elif action == "meeting":
                if self.start_meeting():
                    self.hub.open()
            elif action == "open_meeting":
                self.hub.open()
            elif action == "stop_meeting":
                self.stop_meeting()
            elif action == "take_notes":
                self._take_notes()
            elif action == "dismiss_offer":
                self._offered_call = None
                self.overlay.clear_offer()

    def _preview(self, recording_id: int) -> None:
        """While the key is held, keep re-transcribing what has been said and show it."""
        while self._recording_id == recording_id:
            time.sleep(0.15)
            samples = self.recorder.snapshot()[-PREVIEW_SECONDS * SAMPLE_RATE:]
            if samples.size < 0.7 * SAMPLE_RATE or is_silent(samples):
                continue
            try:
                text = self.stt.transcribe(samples)
            except SpeechError:
                return
            if self._recording_id == recording_id and text:
                self.overlay.set_text(text)

    # --- pipeline (worker thread) ---

    def _worker(self) -> None:
        try:
            self.stt.ensure_server()
            self.stt.warm_up()
            self._idle()
        except SpeechError as exc:
            self._fail(str(exc))
        while True:
            samples, ask = self.jobs.get()
            failed = False
            try:
                failed = not self._process(samples, ask)
            except Exception as exc:
                log.exception("Pipeline failed")
                self._fail(f"Something went wrong: {exc}")
                failed = True
            if self.jobs.empty() and not self._recording_id:
                if failed:
                    self._tray_state("idle")  # the overlay clears its own error after a moment
                else:
                    self._idle()

    def _process(self, samples: np.ndarray, ask: bool) -> bool:
        """Run one recording through the pipeline. False if an error was shown."""
        if is_silent(samples):
            log.info("Nothing heard; skipped")
            return True
        started = time.monotonic()
        try:
            self.stt.ensure_server(wait=20.0)
            transcript = self.stt.transcribe(samples)
        except SpeechError as exc:
            self._fail(str(exc))
            return False
        heard = time.monotonic()
        if not transcript:
            log.info("Empty transcript; skipped")
            return True
        if not self._recording_id:
            self.overlay.set_text(transcript)

        if ask:
            clipboard = ""
            if self.cfg.ask_uses_clipboard:
                clipboard = pyperclip.paste() or ""
                if len(clipboard) > MAX_CLIPBOARD_CHARS:
                    log.warning("Clipboard is too long to send (%d chars); asking without it", len(clipboard))
                    clipboard = ""
            result = self.brain.ask(transcript, clipboard)
            if result is None:
                self._fail(f"{self.brain.last_error}")
                return False
        else:
            if self.cfg.claude_enabled and not self._recording_id:
                self.overlay.working("Polishing")
            result = self.brain.clean(transcript)
            if self.brain.last_error and not self._warned_brain:
                self._warned_brain = True
                self._notify(f"{self.brain.last_error}. Pasting raw transcripts for now.")

        done = time.monotonic()
        self.last_text = result
        self._paste(result)
        log.info("%s: %.1fs audio, whisper %.2fs, claude %.2fs",
                 "ask" if ask else "dictate", samples.size / SAMPLE_RATE, heard - started, done - heard)
        with HISTORY_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"time": datetime.now().isoformat(timespec="seconds"),
                                 "mode": "ask" if ask else "dictate",
                                 "heard": transcript, "pasted": result}, ensure_ascii=False) + "\n")
        return True

    def _paste(self, text: str) -> None:
        keys.wait_for_modifiers_released()
        previous = None
        if self.cfg.restore_clipboard:
            try:
                previous = pyperclip.paste()
            except pyperclip.PyperclipException:
                previous = None
        pyperclip.copy(text)
        time.sleep(0.05)
        keys.send_paste()
        if previous:
            time.sleep(0.4)  # let the target app read the clipboard first
            pyperclip.copy(previous)

    # --- meeting notes ---

    def _meeting_recording(self) -> bool:
        return self.meeting is not None and self.meeting.status == "recording"

    def start_meeting(self) -> bool:
        with self._lock:
            if self.meeting is not None:
                return self._meeting_recording()
            try:
                meeting = MeetingRecorder(self.cfg, self.stt, self.meeting_brain, self._meeting_done)
                meeting.start()
            except Exception as exc:
                log.exception("Could not start meeting recording")
                self._fail(f"Could not start meeting recording: {exc}")
                return False
            self.meeting = meeting
        self.overlay.set_meeting(time.monotonic())
        self._beep(880)
        self.tray.update_menu()
        return True

    def stop_meeting(self) -> None:
        with self._lock:
            if not self._meeting_recording():
                return
            self.meeting.stop()
        self.overlay.set_meeting(None, writing=True)
        self.tray.update_menu()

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
        self.tray.update_menu()
        self._notify(message)
        if path is not None and not was_open:
            self.hub.open(path.name)

    def _open_notes_folder(self) -> None:
        folder = notes_folder(self.cfg)
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(folder)

    # --- call detection (detector thread or pill clicks) ---

    def _call_started(self, call: Call) -> None:
        if self.meeting is not None:
            return
        self._offered_call = call
        self.overlay.offer(call.app)
        self._beep(660)

    def _take_notes(self) -> None:
        call, self._offered_call = self._offered_call, None
        self.overlay.clear_offer()
        if self.start_meeting():
            self._auto_call = call
            self.hub.open()

    def _call_ended(self, call: Call) -> None:
        if self._offered_call is call:
            self._offered_call = None
            self.overlay.clear_offer()
        with self._lock:
            if self._auto_call is not call or not self._meeting_recording():
                return
            self._auto_call = None
            self.stop_meeting()
        self._notify(f"The {call.app} call ended, so the recording stopped. Writing the notes now.")

    # --- tray ---

    def _copy_last(self) -> None:
        if self.last_text:
            pyperclip.copy(self.last_text)

    def _quit(self) -> None:
        self.hotkey.stop()
        meeting = self.meeting
        if meeting is not None:  # do not lose a meeting in progress
            self.overlay.set_meeting(None, writing=True)
            meeting.stop(wait=True)
        self.recorder.close()
        self.tray.stop()
        self.overlay.quit()

    def run(self) -> None:
        self._tray_state("working")
        self.overlay.working("Loading speech model")
        self.tray.run_detached()
        self.hub.start()
        threading.Thread(target=self._worker, name="pipeline", daemon=True).start()
        self.hotkey.start()
        if self.detector is not None:
            self.detector.start()
        log.info("Local Wisper running: dictate=%s ask=+%s model=%s",
                 self.cfg.dictate_hotkey, self.cfg.ask_modifier, self.cfg.stt_model)
        self.overlay.run()  # Tk main loop; returns on Quit


def already_running() -> bool:
    """True if another instance holds the app mutex (kept alive for this process's lifetime)."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    global _mutex
    _mutex = kernel32.CreateMutexW(None, False, "LocalWisperSingleInstance")
    return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS


_mutex = None
