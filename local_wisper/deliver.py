"""Puts finished text into the app the user dictated to, or leaves it on the clipboard if it cannot."""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, Sequence

from . import clipboard, context, keys
from .clipboard import ClipboardError
from .context import ForegroundApp

log = logging.getLogger(__name__)

HOTKEY_SECONDS = 120.0  # longest wait for the user to finish holding the hotkey for the next recording
SETTLE_SECONDS = 0.05  # between writing the clipboard and Ctrl+V
READ_SECONDS = 0.3  # the least time an app gets to read a paste before the clipboard changes again
RESTORE_SECONDS = 0.8  # time for the app to read the text before the old clipboard returns
PASTE_ATTEMPTS = 3  # rewrites when something else is copied just before Ctrl+V
REMOTE_TYPE_MAX_CHARS = 4000  # remote desktop: type text up to this long (about 20 s); paste longer text
REMOTE_KEY_SECONDS = 0.004  # remote desktop: pause after each character, so the link keeps up
REMOTE_SYNC_SECONDS = 1.5  # remote desktop paste: time for the clipboard to reach the other computer
REMOTE_RESTORE_SECONDS = 4.0  # ...and for the remote app to read it, before the old clipboard returns
LOCAL_TYPE_MAX_CHARS = 500  # typing instead of pasting when the clipboard is unavailable

_KEYBOARD_CHARS = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"', "\u2033": '"',
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2015": "-", "\u2212": "-",
    "\u2026": "...", "\u00a0": " ", "\u2007": " ", "\u2009": " ", "\u202f": " ",
})


@dataclass(frozen=True)
class Outcome:
    how: str          # "pasted", "typed" or "copied" (left for the user to paste)
    reason: str = ""  # for "copied": "window" (another window is in front now), "admin" (the window runs
                      # as administrator), "partial" (typing stopped half-way: the rest is on the clipboard),
                      # "keys" (modifier keys stayed held), "failed" (nothing worked, and the text may
                      # not be on the clipboard either), "half" (typing stopped half-way, and the
                      # clipboard could not be written)


def keyboard_text(text: str) -> str:
    """Typographic quotes, dashes, ellipses and spaces as the characters found on a keyboard."""
    text = re.sub(r"(?<=\S) ?\u2014 ?(?=\S)", " - ", text)  # "one\u2014two" must not become "one-two"
    return text.translate(_KEYBOARD_CHARS)


def _wait_for_keys(hotkey_held: Callable[[], bool]) -> bool:
    """Wait until no hotkey or modifier is held: our keys would mix with them and end a recording that
    is already running. False if they stay down."""
    deadline = time.monotonic() + HOTKEY_SECONDS
    while time.monotonic() < deadline:
        if hotkey_held():
            time.sleep(0.01)
        elif keys.wait_for_modifiers_released():
            if not hotkey_held():
                return True
        elif not hotkey_held():
            return False
    return False


def _obstacle(app: ForegroundApp | None, hotkey_held: Callable[[], bool]) -> str:
    """Why keys may not be sent to `app` right now (an Outcome reason), "" if they may."""
    if not _wait_for_keys(hotkey_held):
        return "keys"
    if app is None or not context.in_front(app):
        return "window"
    return "admin" if context.is_elevated(app) else ""


def _type(send: Callable, characters: Sequence, app: ForegroundApp | None, hotkey_held: Callable[[], bool],
          pause: float = 0.0) -> tuple[str, int]:
    """Send one character at a time. Returns the obstacle that stopped it ("" if none) and how many were sent."""
    for i, character in enumerate(characters):
        # Typing can take seconds: the user may switch windows or start the next recording meanwhile.
        if i == 0 or hotkey_held() or keys.modifiers_down() or not context.in_front(app):
            if reason := _obstacle(app, hotkey_held):
                return reason, i
        if not send(character):
            return "window", i  # the lock screen or an administrator prompt has the keyboard
        time.sleep(pause)
    return "", len(characters)


class Deliverer:
    """Delivers text, one call at a time, and brings the user's own clipboard back afterwards."""

    def __init__(self, restore: bool) -> None:
        self._restore = restore
        self._lock = threading.RLock()  # guards the fields below against the restore timer
        self._original: clipboard.Snapshot | None = None  # the user's clipboard, while ours is on it
        self._ours = 0  # clipboard sequence number of our last write
        self._our_text = ""
        self._timer: threading.Timer | None = None
        self._stopping = threading.Event()
        self._read_by = float("-inf")  # monotonic: by then the app has read what the last Ctrl+V pasted

    def deliver(self, text: str, target: ForegroundApp | None,
                hotkey_held: Callable[[], bool] = lambda: False) -> Outcome:
        """Put `text` into `target`. If that is unknown (None) it goes to the clipboard: whatever is in front
        by now may not be where the user was typing."""
        self._let_app_read()
        if self._stopping.is_set():
            return self._leave(text, "keys", target)
        stop = self._stopping.is_set
        held, hotkey_held = hotkey_held, lambda: not stop() and held()
        if target is None:
            return self._leave(text, "window", None)
        outcome = self._type_remote(text, target, hotkey_held) if context.is_remote(target) else None
        return outcome or self._paste(text, target, hotkey_held)

    def stop(self) -> None:
        """The app is closing: stop typing and waiting. What is left of the text goes to the clipboard."""
        self._stopping.set()

    def flush(self) -> None:
        """Bring the user's clipboard back now if that is still pending: on quit, and before anything
        else reads or borrows the clipboard."""
        self._let_app_read()
        self._put_back(self._ours)

    # --- ways to deliver ---

    def _type_remote(self, text: str, app: ForegroundApp, hotkey_held: Callable[[], bool]) -> Outcome | None:
        """Type the text as keystrokes into a remote-desktop window: the remote computer gets the
        keys right away, while its copy of the clipboard can lag behind (Jump Desktop pasted the
        previous clipboard). None if the text cannot be typed on the current keyboard layout."""
        typeable = keyboard_text(text)
        if len(typeable) > REMOTE_TYPE_MAX_CHARS:
            return None
        groups = keys.keystrokes_for(typeable, app.hwnd)
        if groups is None:
            log.info("Text has characters not on the keyboard layout; pasting into the remote desktop instead")
            return None
        reason, sent = _type(lambda group: not self._stopping.is_set() and keys.send_keys(*group), groups, app, hotkey_held, REMOTE_KEY_SECONDS)
        return self._after_typing(text, typeable.replace("\r\n", "\n"), reason, sent, app)

    def _after_typing(self, text: str, typed: str, reason: str, sent: int, app: ForegroundApp) -> Outcome:
        """What was typed stays; only the rest goes to the clipboard, so pasting it completes the text."""
        if not reason:
            return Outcome("typed")
        if sent == 0:
            return self._leave(text, reason, app)
        outcome = self._leave(typed[sent:], "partial", app)
        return Outcome("copied", "half") if outcome.reason == "failed" else outcome

    def _paste(self, text: str, app: ForegroundApp | None, hotkey_held: Callable[[], bool]) -> Outcome:
        """Paste via the clipboard. Remote-desktop windows (Jump Desktop, RDP, AnyDesk...) sync the
        clipboard to the other computer in the background, so wait for that before Ctrl+V and keep
        the text on the clipboard longer before restoring the old contents."""
        remote = context.is_remote(app)
        written = False
        for _ in range(PASTE_ATTEMPTS + 1):
            # Checked before touching the clipboard and again right before the keys go out.
            if reason := _obstacle(app, hotkey_held):
                return self._leave(text, reason, app)
            if self._stopping.is_set():
                return self._leave(text, "keys", app)
            if written and self._holds(text):
                if self._stopping.is_set():
                    return self._leave(text, "keys", app)
                if not keys.send_paste(remote=remote):
                    return self._leave(text, "window", app)
                self._read_by = time.monotonic() + (REMOTE_RESTORE_SECONDS if remote else READ_SECONDS)
                self._put_back_later(REMOTE_RESTORE_SECONDS if remote else RESTORE_SECONDS)
                return Outcome("pasted")
            try:
                self._borrow(text, private=not remote)
            except ClipboardError as exc:
                log.warning("Could not write the clipboard: %s", exc)
                self._put_back_later(RESTORE_SECONDS)  # an earlier delivery may still be waiting for it
                return self._type_local(text, app, hotkey_held)
            written = True
            time.sleep(REMOTE_SYNC_SECONDS if remote else SETTLE_SECONDS)
        return self._leave(text, "failed", app)

    def _type_local(self, text: str, app: ForegroundApp | None, hotkey_held: Callable[[], bool]) -> Outcome:
        """Type short text when the clipboard is unavailable. Not for remote desktops, which drop keys
        without a scan code, nor for text with line breaks or tabs, which could send a message or move on."""
        if context.is_remote(app) or len(text) > LOCAL_TYPE_MAX_CHARS or re.search(r"[\r\n\t]", text):
            return self._leave(text, "failed", app)
        reason, sent = _type(lambda ch: not self._stopping.is_set() and keys.send_character(ch), text, app, hotkey_held)
        return self._after_typing(text, text, reason, sent, app)

    def _leave(self, text: str, reason: str, app: ForegroundApp | None) -> Outcome:
        """Keep the text on the clipboard for the user to paste; their old clipboard does not come back."""
        with self._lock:
            try:
                # Without reading it: whoever copied last may be slow to supply it.
                if not self._ours or clipboard.sequence_number() != self._ours or self._our_text != text:
                    self._write_for_sure(text, private=not context.is_remote(app))
                self._cancel_timer()
                self._original = None
            except ClipboardError as exc:
                log.warning("Could not leave the text on the clipboard: %s", exc)
                self._put_back_later(RESTORE_SECONDS)  # an earlier delivery may still be waiting for it
                reason = "failed"
        log.info("Text not put into the app (%s)", reason)
        return Outcome("copied", reason)

    def _write_for_sure(self, text: str, private: bool) -> None:
        """The user is about to be told to press Ctrl+V, so another program's copy must not have replaced this."""
        for _ in range(PASTE_ATTEMPTS):
            if clipboard.write_text(text, private=private) or self._holds(text):
                return
        raise ClipboardError("other programs keep replacing it")

    # --- borrowing the clipboard ---

    def _let_app_read(self) -> None:
        """Ctrl+V only asks the app to paste: changing the clipboard at once would paste the wrong thing."""
        time.sleep(max(0.0, self._read_by - time.monotonic()))

    def _holds(self, text: str) -> bool:
        try:
            return clipboard.read_text() == text
        except ClipboardError:
            return False

    def _borrow(self, text: str, private: bool) -> None:
        """Write our text. If an earlier delivery's text is still there, its saved original is kept.
        Remote text is not marked private: the remote client might then not send it across."""
        with self._lock:
            self._cancel_timer()
            for _ in range(PASTE_ATTEMPTS):
                expected = self._ours
                if self._restore and (self._original is None or clipboard.sequence_number() != self._ours):
                    self._original = clipboard.save()
                    if self._original is None:
                        log.warning("The clipboard could not be saved, so it will not come back after this paste")
                    expected = self._original.sequence if self._original else 0
                try:
                    # A copy made since then is not in what we saved, so it must not be overwritten.
                    self._ours = clipboard.write_text(text, private=private, expected=expected if self._restore else 0)
                except clipboard.Overtaken:
                    continue
                self._our_text = text
                return
            raise ClipboardError("other programs keep replacing it")

    def _put_back_later(self, delay: float) -> None:
        with self._lock:
            if self._original is None:
                return
            self._cancel_timer()
            self._timer = threading.Timer(delay, self._put_back, args=(self._ours,))
            self._timer.daemon = True
            self._timer.start()

    def _put_back(self, ours: int) -> None:
        with self._lock:
            if self._original is None or ours != self._ours:
                return  # nothing pending, or this timer fired just as a newer delivery took over
            self._cancel_timer()
            original, self._original = self._original, None
            if clipboard.sequence_number() != ours:
                log.info("Something else was copied meanwhile; leaving it on the clipboard")
                return
            try:
                clipboard.restore(original, ours)
            except ClipboardError as exc:
                log.warning("Could not bring the old clipboard back: %s", exc)

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
