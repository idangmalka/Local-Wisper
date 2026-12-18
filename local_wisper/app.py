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

from . import context, dictionary, keys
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
TAP_SECONDS = 0.3  # a hotkey press shorter than this is a tap, not a hold
REMOTE_TYPE_MAX_CHARS = 4000  # remote desktop: type text up to this long (about 20 s); paste longer text
REMOTE_SYNC_SECONDS = 1.5  # remote desktop paste: time for the clipboard to reach the other computer
REMOTE_RESTORE_SECONDS = 4.0  # ...and for the remote app to read it, before the old clipboard returns
DOUBLE_TAP_GAP = 0.4  # a second tap within this time after the first locks dictation on (hands-free)
MAX_CLIPBOARD_CHARS = 50_000
MAX_SELECTION_CHARS = 20_000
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
        self.jobs: queue.Queue[tuple[np.ndarray, bool, context.ForegroundApp | None]] = queue.Queue()
        self._target: context.ForegroundApp | None = None  # the app in front when recording started
        self.meeting: MeetingRecorder | None = None  # set from start until the notes are written
        self.last_meeting_id = ""
        self.detector = MeetingDetector(self._call_started, self._call_ended) if cfg.meeting_auto_detect else None
        self._offered_call: Call | None = None  # detected call the pill is offering to take notes for
        self._auto_call: Call | None = None  # call whose recording was started from the offer
        self.last_text = ""
        self._lock = threading.RLock()  # guards starting/stopping recordings and meetings
        self._manual = False  # hands-free: started from the pill or locked on by a double tap
        self._manual_ask = False  # a hands-free recording locked on with the ask modifier
        self._swallow_release = False
        self._pressed_at = 0.0  # monotonic time the hotkey went down for the current recording
        self._tap_until = 0.0  # a quick tap was released: a second press before this locks recording on
        self._tap_ask = False
        self._recording_id = 0  # bumped per recording; 0 while not recording
        self._next_id = 0
        self._warned_brain = False
        self.hotkey = keys.PushToTalk(cfg.dictate_hotkey, cfg.ask_modifier,
                                      self._on_start, self._on_stop, self.overlay.set_ask)
        hint = f"hold {cfg.dictate_hotkey} to dictate (double-tap: hands-free)"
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
                pystray.MenuItem("Reset pill position", lambda: self.overlay.reset_position()),
                pystray.MenuItem("Settings", lambda: self.hub.open("settings")),
                pystray.MenuItem("Open config.toml", lambda: os.startfile(PROJECT_DIR / "config.toml")),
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
        self._manual, self._manual_ask = manual, False
        self._pressed_at, self._tap_until = time.monotonic(), 0.0
        try:
            self._target = context.foreground_app()
        except Exception:
            log.warning("Could not identify the app in front", exc_info=True)
            self._target = None
        self._tray_state("recording")
        self.overlay.recording(manual=manual)
        self._beep(880)
        if self.cfg.live_preview and self.cfg.overlay != "off":
            threading.Thread(target=self._preview, args=(self._recording_id,), daemon=True).start()

    def _end(self, ask: bool, cancelled: bool) -> None:
        self._recording_id = 0
        self._manual = self._manual_ask = False
        self._tap_until = 0.0
        samples = self.recorder.stop()
        if cancelled or samples.size < MIN_SECONDS * SAMPLE_RATE:
            if self.jobs.empty():
                self._idle()
            return
        self._beep(660)
        self._tray_state("working")
        self.overlay.working("Asking Claude" if ask else "Transcribing")
        self.jobs.put((samples, ask, self._target))

    def _on_start(self) -> None:
        with self._lock:
            if self._recording_id and not self._manual and time.monotonic() < self._tap_until:
                # Second tap of a double tap: keep recording hands-free until the hotkey is pressed again.
                self._manual, self._manual_ask, self._tap_until = True, self._tap_ask, 0.0
                self._swallow_release = True
                self.overlay.hands_free()
                self._beep(1175, 60)
                log.info("Hands-free dictation on")
            elif self._recording_id:  # pressing the hotkey during a hands-free recording finishes it
                self._swallow_release = True
                self._end(self._manual_ask, False)
            else:
                self._begin(manual=False)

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
                self._end(self._manual_ask, cancelled=action == "cancel")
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
                text = self.stt.transcribe(samples, quick=True)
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
            samples, ask, target = self.jobs.get()
            failed = False
            try:
                failed = not self._process(samples, ask, target)
            except Exception as exc:
                log.exception("Pipeline failed")
                self._fail(f"Something went wrong: {exc}")
                failed = True
            if self.jobs.empty() and not self._recording_id:
                if failed:
                    self._tray_state("idle")  # the overlay clears its own error after a moment
                else:
                    self._idle()

    def _selection(self, target: context.ForegroundApp | None) -> str | None:
        """Text selected in the app the recording was made for, "" if none; None if it is too long."""
        if target is None or not self.cfg.use_selection or not self.cfg.claude_enabled:
            return ""
        if context.user32.GetForegroundWindow() != target.hwnd:
            log.info("The window in front changed since recording started; not reading a selection")
            return ""
        text = context.selected_text(target, MAX_SELECTION_CHARS)
        if len(text) > MAX_SELECTION_CHARS:
            self._fail(f"The selection is too long to edit (more than {MAX_SELECTION_CHARS:,} characters)")
            return None
        return text

    def _process(self, samples: np.ndarray, ask: bool, target: context.ForegroundApp | None = None) -> bool:
        """Run one recording through the pipeline. False if an error was shown."""
        if is_silent(samples):
            log.info("Nothing heard; skipped")
            return True
        # Read the selection now, right after release, before anything else can change it.
        selection = self._selection(target) if ask else ""
        if selection is None:
            return False
        app_name = target.name if target is not None and self.cfg.app_aware else ""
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
            if selection and not self._recording_id:
                self.overlay.working("Editing selection")
            result = self.brain.ask(transcript, clipboard, selection, app_name)
            if result is None:
                self._fail(f"{self.brain.last_error}")
                return False
        else:
            if self.cfg.claude_enabled and not self._recording_id:
                self.overlay.working("Polishing")
            entries = dictionary.load()  # read every time, so edits apply without a restart
            result = self.brain.clean(transcript, app_name, entries["words"], entries["snippets"])
            if self.brain.last_error and not self._warned_brain:
                self._warned_brain = True
                self._notify(f"{self.brain.last_error}. Pasting raw transcripts for now.")

        done = time.monotonic()
        self.last_text = result
        if not (context.is_remote(target) and self._type_remote(result, target)):
            self._paste(result, remote=context.is_remote(target))
        mode = "edit" if selection else "ask" if ask else "dictate"
        provider = self.brain.last_provider or "raw transcript (no model)"
        log.info("%s in %s: %.1fs audio, whisper %.2fs, %s %.2fs", mode, app_name or "unknown app",
                 samples.size / SAMPLE_RATE, heard - started, provider, done - heard)
        with HISTORY_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"time": datetime.now().isoformat(timespec="seconds"),
                                 "mode": "ask" if ask else "dictate", "model": provider,
                                 "heard": transcript, "pasted": result}, ensure_ascii=False) + "\n")
        return True

    def _type_remote(self, text: str, target: context.ForegroundApp) -> bool:
        """Type the text as keystrokes into a remote-desktop window: the remote computer gets the
        keys right away, while its copy of the clipboard can lag behind (Jump Desktop pasted the
        previous clipboard). False if the text cannot be typed on the current keyboard layout."""
        if len(text) > REMOTE_TYPE_MAX_CHARS:
            return False
        groups = keys.keystrokes_for(text, target.hwnd)
        if groups is None:
            log.info("Text has characters not on the keyboard layout; pasting into the remote desktop instead")
            return False
        keys.wait_for_modifiers_released()
        keys.type_keys(groups)
        return True

    def _paste(self, text: str, remote: bool = False) -> None:
        """Paste via the clipboard. Remote-desktop windows (Jump Desktop, RDP, AnyDesk...) sync the
        clipboard to the other computer in the background, so wait for that before Ctrl+V and keep
        the text on the clipboard longer before restoring the old contents."""
        keys.wait_for_modifiers_released()
        previous = None
        if self.cfg.restore_clipboard:
            try:
                previous = pyperclip.paste()
            except pyperclip.PyperclipException:
                previous = None
        pyperclip.copy(text)
        time.sleep(REMOTE_SYNC_SECONDS if remote else 0.05)
        keys.send_paste(remote=remote)
        if not previous:
            return
        if remote:
            # Restore later without blocking the next dictation; skip it if something else was copied meanwhile.
            def restore() -> None:
                try:
                    if pyperclip.paste() == text:
                        pyperclip.copy(previous)
                except pyperclip.PyperclipException:
                    pass
            threading.Timer(REMOTE_RESTORE_SECONDS, restore).start()
            return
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

    def restart(self) -> str | None:
        """Start a fresh copy (which waits for this one to exit) and quit. Returns an error, or None."""
        from .settings import spawn_replacement

        with self._lock:
            if self.meeting is not None:
                return "A meeting is being recorded. Stop the meeting first, then save again."
            try:
                spawn_replacement()
            except OSError as exc:
                log.exception("Could not restart")
                return f"Could not restart: {exc}"
        log.info("Restarting to apply new settings")
        threading.Timer(0.5, self._quit).start()  # let the HTTP reply go out first
        return None

    def run(self) -> None:
        self._tray_state("working")
        self.overlay.working("Loading speech model")
        self.tray.run_detached()
        self.hub.start()
        threading.Thread(target=self._worker, name="pipeline", daemon=True).start()
        if self.cfg.use_selection and self.cfg.claude_enabled:
            context.warm_up()
        self.hotkey.start()
        if self.detector is not None:
            self.detector.start()
        log.info("Local Wisper running: dictate=%s ask=+%s model=%s",
                 self.cfg.dictate_hotkey, self.cfg.ask_modifier, self.cfg.stt_model)
        self.overlay.run()  # Tk main loop; returns on Quit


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
