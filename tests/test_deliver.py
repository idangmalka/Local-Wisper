"""Delivery against a pretend desktop: windows, keyboard, clipboard and clock. Nothing real is touched."""

import contextlib
import os
from types import SimpleNamespace

import pytest

from local_wisper import clipboard, context, deliver, keys
from local_wisper.clipboard import ClipboardError, Snapshot
from local_wisper.context import ForegroundApp
from local_wisper.deliver import Deliverer, Outcome, keyboard_text

EDITOR = ForegroundApp(10, 1, "notepad.exe", "Notepad", "Notepad")
OTHER = ForegroundApp(20, 2, "slack.exe", "Slack", "Chrome")
JUMP = ForegroundApp(30, 3, "JumpClient.exe", "Jump Desktop", "Jump")
OWNERS = {11: 10}  # window 11 is a popup of the editor
IMAGE = Snapshot(((8, b"picture"),))


class SavedText(str):
    """A snapshot of copied text that still compares as that text."""


class Desktop:
    def __init__(self):
        self.now, self.events = 0.0, []       # events: (time, function), run as the clock passes them
        self.front, self.down, self.elevated = EDITOR.hwnd, set(), set()
        self.clip, self.sequence, self.locked, self.saveable = IMAGE, 1, False, True
        self.pasted, self.typed, self.private = [], "", None
        self.keyboard_blocked = False

    # clock
    def at(self, when, fn):
        self.events.append((when, fn))

    def sleep(self, seconds):
        self.now += seconds
        due = sorted((e for e in self.events if e[0] <= self.now), key=lambda e: e[0])
        self.events = [e for e in self.events if e[0] > self.now]
        for _, fn in due:
            fn()

    def timer(self, delay, fn, args=()):
        timer = SimpleNamespace(live=True, cancel=lambda: setattr(timer, "live", False))
        timer.start = lambda: self.at(self.now + delay, lambda: timer.live and fn(*args))
        return timer

    # clipboard
    def copy(self, contents):
        if self.locked:
            raise ClipboardError("locked")
        self.clip, self.sequence = contents, self.sequence + 1

    def write_text(self, text, private=True, expected=0):
        if expected and self.sequence != expected:
            raise clipboard.Overtaken("something else was copied")
        self.copy(text)
        self.private = private
        return self.sequence

    def read_text(self):
        if self.locked:
            raise ClipboardError("locked")
        return self.clip if isinstance(self.clip, str) else ""

    def read_copied(self, number, previous):
        if self.sequence != number:
            raise clipboard.Overtaken("something else was copied")
        text = self.read_text()
        if previous is not None:
            self.copy(previous)
        return text

    def save(self):
        if not self.saveable or self.locked:
            return None
        saved = SavedText(self.clip) if isinstance(self.clip, str) else Snapshot(self.clip.formats)
        object.__setattr__(saved, "sequence", self.sequence)
        return saved

    # keyboard
    def send_keys(self, *events, gap=0.0):
        if self.keyboard_blocked:
            return False
        for vk, is_down in events:
            if vk == keys.VK_V and is_down:
                assert not self.down, "pasted with modifier keys held"
                self.pasted.append((self.front, self.clip))
        return True

    def send_character(self, ch):
        assert not self.down, "typed with modifier keys held"
        self.typed += ch
        return True


@pytest.fixture
def desktop(monkeypatch):
    d = Desktop()
    clock = SimpleNamespace(monotonic=lambda: d.now, sleep=d.sleep)
    monkeypatch.setattr(deliver, "time", clock)
    monkeypatch.setattr(keys, "time", clock)
    monkeypatch.setattr(context, "time", clock)
    monkeypatch.setattr(deliver.threading, "Timer", d.timer)
    monkeypatch.setattr(keys, "_down", lambda vk: vk in d.down)
    monkeypatch.setattr(keys, "send_keys", d.send_keys)
    monkeypatch.setattr(keys, "send_character", d.send_character)
    # One "key" per character, so that remote typing can be read back; é is not on this keyboard.
    monkeypatch.setattr(keys, "keystrokes_for",
                        lambda text, hwnd: None if "é" in text else [[(ord(c), True)] for c in text])
    monkeypatch.setattr(context, "user32", SimpleNamespace(
        GetForegroundWindow=lambda: d.front, GetClipboardOwner=lambda: 0,
        GetAncestor=lambda hwnd, kind: OWNERS.get(hwnd, hwnd) if kind == 3 else hwnd))  # GA_ROOTOWNER
    monkeypatch.setattr(context, "is_elevated", lambda app: app.hwnd in d.elevated)
    monkeypatch.setattr(context, "foreground_app", lambda: {10: EDITOR, 20: OTHER, 30: JUMP}.get(d.front))
    for name in ("save", "write_text", "read_text", "read_copied"):
        monkeypatch.setattr(clipboard, name, getattr(d, name))
    monkeypatch.setattr(clipboard, "restore", lambda snapshot, expected=0: d.copy(snapshot))
    monkeypatch.setattr(clipboard, "sequence_number", lambda: d.sequence)
    return d


def remote_typing(desktop, monkeypatch, on_character=lambda count: None):
    """Record what is typed into the remote desktop; `on_character` runs after each one."""
    typed = []

    def send(*events, gap=0.0):
        assert not desktop.down, "typed with modifier keys held"
        if (keys.VK_V, True) in events and (keys.VK_LCONTROL, True) in events:
            return desktop.send_keys(*events)
        typed.append(chr(events[0][0]))
        on_character(len(typed))
        return not desktop.keyboard_blocked

    monkeypatch.setattr(keys, "send_keys", send)
    desktop.front = JUMP.hwnd
    return typed


def test_pastes_at_once_and_brings_the_old_clipboard_back_later(desktop):
    assert Deliverer(True).deliver("hello", EDITOR) == Outcome("pasted")
    assert desktop.now < 0.1
    assert desktop.pasted == [(10, "hello")] and desktop.private
    desktop.sleep(0.5)
    assert desktop.clip == "hello"
    desktop.sleep(0.5)
    assert desktop.clip == IMAGE


def test_without_restore_the_text_stays(desktop):
    Deliverer(False).deliver("hello", EDITOR)
    desktop.sleep(10)
    assert desktop.clip == "hello"


def test_something_copied_after_the_paste_is_not_overwritten(desktop):
    Deliverer(True).deliver("hello", EDITOR)
    desktop.copy("copied by the user")
    desktop.sleep(10)
    assert desktop.clip == "copied by the user"


def test_overlapping_deliveries_bring_back_the_first_original(desktop):
    deliverer = Deliverer(True)
    deliverer.deliver("same", EDITOR)
    desktop.sleep(0.7)
    deliverer.deliver("same", EDITOR)
    desktop.sleep(0.5)  # past the first delivery's time, before the second's
    assert desktop.clip == "same"
    desktop.sleep(1)
    assert desktop.clip == IMAGE
    assert desktop.pasted == [(10, "same")] * 2


def test_a_timer_that_fires_during_a_newer_delivery_does_nothing(desktop):
    deliverer = Deliverer(True)
    deliverer.deliver("one", EDITOR)
    stale = deliverer._ours
    deliverer.deliver("two", EDITOR)
    deliverer._put_back(stale)
    assert desktop.clip == "two"


def test_flush_restores_early_and_only_once(desktop):
    deliverer = Deliverer(True)
    deliverer.flush()
    assert desktop.now == 0
    deliverer.deliver("hello", EDITOR)
    desktop.at(desktop.now + 0.25, lambda: desktop.pasted.append(desktop.clip))  # a slow app reads the paste
    deliverer.flush()
    assert desktop.pasted[-1] == "hello" and desktop.now < 0.4
    assert desktop.clip == IMAGE
    sequence = desktop.sequence
    desktop.sleep(10)
    assert desktop.sequence == sequence


def test_another_window_in_front_gets_nothing(desktop):
    desktop.front = OTHER.hwnd
    assert Deliverer(True).deliver("hello", EDITOR) == Outcome("copied", "window")
    desktop.sleep(10)
    assert desktop.pasted == [] and desktop.clip == "hello"


def test_a_window_change_just_before_the_keys_is_noticed(desktop):
    desktop.at(0.03, lambda: setattr(desktop, "front", OTHER.hwnd))
    assert Deliverer(True).deliver("hello", EDITOR) == Outcome("copied", "window")
    desktop.sleep(10)
    assert desktop.pasted == [] and desktop.clip == "hello"


def test_a_second_delivery_lets_the_app_read_the_first(desktop):
    deliverer = Deliverer(True)
    deliverer.deliver("one", EDITOR)
    read = []
    desktop.at(desktop.now + 0.25, lambda: read.append(desktop.clip))
    deliverer.deliver("two", EDITOR)
    assert read == ["one"]


def test_a_blocked_keyboard_leaves_the_text_on_the_clipboard(desktop, monkeypatch):
    desktop.keyboard_blocked = True
    assert Deliverer(True).deliver("hello", EDITOR) == Outcome("copied", "window")
    desktop.sleep(10)
    assert desktop.clip == "hello"
    remote_typing(desktop, monkeypatch)
    assert Deliverer(True).deliver("remote", JUMP) == Outcome("copied", "window")
    assert desktop.clip == "remote"


def test_a_failed_copy_still_brings_back_an_earlier_original(desktop):
    deliverer = Deliverer(True)
    deliverer.deliver("one", EDITOR)
    desktop.locked, desktop.front = True, OTHER.hwnd
    assert deliverer.deliver("two", EDITOR) == Outcome("copied", "failed")
    desktop.locked = False
    desktop.sleep(1)
    assert desktop.clip == IMAGE


def test_a_popup_of_the_same_window_is_fine(desktop):
    desktop.front = 11
    assert Deliverer(True).deliver("hello", EDITOR) == Outcome("pasted")
    desktop.front = EDITOR.hwnd
    popup = ForegroundApp(11, 1, "notepad.exe", "Notepad", "Popup")
    assert Deliverer(True).deliver("hello", popup) == Outcome("pasted")


def test_no_window_in_front_or_target_closed(desktop, monkeypatch):
    desktop.front = 0
    monkeypatch.setitem(OWNERS, EDITOR.hwnd, 0)
    assert Deliverer(True).deliver("hello", EDITOR) == Outcome("copied", "window")


def test_an_unknown_target_gets_a_copy(desktop):
    desktop.front = OTHER.hwnd
    assert Deliverer(True).deliver("hello", None) == Outcome("copied", "window")
    assert desktop.pasted == [] and desktop.clip == "hello"


def test_administrator_windows_get_a_copy_instead(desktop):
    desktop.elevated = {EDITOR.hwnd}
    assert Deliverer(True).deliver("hello", EDITOR) == Outcome("copied", "admin")
    assert desktop.pasted == [] and desktop.clip == "hello"


def test_waits_while_the_next_recording_is_being_held(desktop):
    desktop.down = {0x11, 0x12}
    desktop.at(20, desktop.down.clear)
    assert Deliverer(True).deliver("hello", EDITOR, lambda: bool(desktop.down)) == Outcome("pasted")
    assert 20 <= desktop.now < 20.2


def test_a_hotkey_pressed_while_settling_delays_the_paste(desktop):
    desktop.at(0.03, lambda: desktop.down.update({0x11, 0x12}))
    desktop.at(9, desktop.down.clear)
    desktop.at(5, lambda: desktop.copy("copied meanwhile"))
    assert Deliverer(True).deliver("hello", EDITOR, lambda: bool(desktop.down)) == Outcome("pasted")
    assert desktop.pasted == [(10, "hello")]
    desktop.sleep(1)
    assert desktop.clip == "copied meanwhile"


def test_a_stuck_modifier_means_no_paste(desktop):
    desktop.down = {0x10}
    assert Deliverer(True).deliver("hello", EDITOR) == Outcome("copied", "keys")
    assert 3 <= desktop.now < 3.1


def test_an_endless_hold_gives_up(desktop):
    assert Deliverer(True).deliver("hello", EDITOR, lambda: True) == Outcome("copied", "keys")
    assert 120 <= desktop.now < 121


def test_a_clipboard_that_cannot_be_saved_does_not_stop_the_paste(desktop, caplog):
    desktop.saveable = False
    assert Deliverer(True).deliver("hello", EDITOR) == Outcome("pasted")
    desktop.sleep(10)
    assert desktop.clip == "hello" and "will not come back" in caplog.text


def test_a_locked_clipboard_types_short_text(desktop):
    desktop.locked = True
    assert Deliverer(True).deliver("Hello שלום 😀", EDITOR) == Outcome("typed")
    assert desktop.typed == "Hello שלום 😀" and desktop.pasted == []


@pytest.mark.parametrize("text, app", [("two\nlines", EDITOR), ("x" * 501, EDITOR), ("é", JUMP)])
def test_a_locked_clipboard_fails_plainly_when_typing_is_not_safe(desktop, text, app):
    desktop.locked, desktop.front = True, app.hwnd
    assert Deliverer(True).deliver(text, app) == Outcome("copied", "failed")
    assert desktop.typed == ""


def test_remote_desktops_get_typed_keyboard_characters(desktop, monkeypatch):
    typed = remote_typing(desktop, monkeypatch)
    text = "\u201cIt\u2019s\u201d one\u2014two \u2014 3\u20135\u2026\u00a0ok"
    assert Deliverer(True).deliver(text, JUMP) == Outcome("typed")
    assert "".join(typed) == "\"It's\" one - two - 3-5... ok" == keyboard_text(text)
    assert desktop.clip == IMAGE


def test_remote_typing_stops_when_the_window_changes(desktop, monkeypatch):
    typed = remote_typing(desktop, monkeypatch,
                          lambda count: count == 15 and setattr(desktop, "front", OTHER.hwnd))
    text = "It\u2019s " + "x" * 100
    assert Deliverer(True).deliver(text, JUMP) == Outcome("copied", "partial")
    assert len(typed) == 15 and "".join(typed) + desktop.clip == keyboard_text(text)


def test_remote_typing_pauses_while_the_hotkey_is_held(desktop, monkeypatch):
    def press(count):
        if count == 15:
            desktop.down = {0x11, 0x12}
            desktop.at(desktop.now + 8, desktop.down.clear)

    typed = remote_typing(desktop, monkeypatch, press)
    assert Deliverer(True).deliver("y" * 40, JUMP, lambda: bool(desktop.down)) == Outcome("typed")
    assert len(typed) == 40 and desktop.now > 8


@pytest.mark.parametrize("text", ["café", "z" * 4001])
def test_remote_paste_waits_for_the_clipboard_to_cross(desktop, monkeypatch, text):
    typed = remote_typing(desktop, monkeypatch)
    assert Deliverer(True).deliver(text, JUMP) == Outcome("pasted")
    assert typed == [] and desktop.pasted == [(30, text)] and not desktop.private
    assert 1.5 <= desktop.now < 1.6
    desktop.sleep(3.9)
    assert desktop.clip == text
    desktop.sleep(0.2)
    assert desktop.clip == IMAGE


def test_the_next_step_waits_for_a_slow_remote_desktop(desktop, monkeypatch):
    remote_typing(desktop, monkeypatch)
    deliverer = Deliverer(True)
    deliverer.deliver("caf\u00e9", JUMP)
    read = []
    desktop.at(desktop.now + 3.5, lambda: read.append(desktop.clip))
    deliverer.flush()
    assert read == ["caf\u00e9"] and desktop.clip == IMAGE


def test_something_the_user_copies_during_a_selection_read_wins(desktop, monkeypatch):
    def copy_twice():
        desktop.copy("the selection")
        desktop.at(desktop.now + 0.02, lambda: setattr(desktop, "front", OTHER.hwnd) or desktop.copy("from the user"))

    monkeypatch.setattr(keys, "send_copy", copy_twice)
    assert context.copy_selection(EDITOR) is None
    desktop.sleep(5)
    assert desktop.clip == "from the user"


def test_a_second_copy_by_an_unknown_program_is_left_alone(desktop, monkeypatch):
    def copy_twice():
        desktop.copy("the selection")
        desktop.at(desktop.now + 0.02, lambda: desktop.copy("from elsewhere"))

    monkeypatch.setattr(keys, "send_copy", copy_twice)
    assert context.copy_selection(EDITOR) is None and desktop.clip == "from elsewhere"
    monkeypatch.setattr(context, "_copied_by", lambda app: True)  # known to be the app: it added a format
    desktop.clip = IMAGE
    assert context.copy_selection(EDITOR) == "from elsewhere" and desktop.clip == IMAGE


@pytest.mark.parametrize("earlier", [False, True])  # with and without a paste whose restore is still to come
def test_a_copy_made_just_before_we_write_is_not_lost(desktop, monkeypatch, earlier):
    deliverer = Deliverer(True)
    if earlier:
        deliverer.deliver("first", EDITOR)
    write, raced = desktop.write_text, []

    def write_text(text, private=True, expected=0):
        if not raced:
            raced.append(desktop.copy("from the user"))
        return write(text, private, expected)

    monkeypatch.setattr(clipboard, "write_text", write_text)
    assert deliverer.deliver("dictated", EDITOR) == Outcome("pasted")
    desktop.sleep(5)
    assert desktop.pasted[-1] == (10, "dictated") and desktop.clip == "from the user"


def test_the_real_write_refuses_to_replace_a_newer_copy(monkeypatch):
    """Without the fake desktop, whose write_text is not the real one. No clipboard is touched."""
    emptied = []
    monkeypatch.setattr(clipboard, "_opened", lambda: contextlib.nullcontext(SimpleNamespace(written=8)))
    monkeypatch.setattr(clipboard, "sequence_number", lambda: 7)
    monkeypatch.setattr(clipboard, "user32", SimpleNamespace(
        EmptyClipboard=lambda: emptied.append(True) or True, SetClipboardData=lambda fmt, handle: handle))
    with pytest.raises(clipboard.Overtaken):
        clipboard.write_text("dictated", expected=6)
    assert not emptied
    assert clipboard.write_text("dictated", expected=7) == 8 and emptied


@pytest.mark.parametrize("order", [(13, 50000), (50000, 13)])
@pytest.mark.parametrize("picture", [900, 5000])  # too big together with the text, or already alone
def test_the_text_of_a_copy_that_is_too_big_is_kept(monkeypatch, order, picture):
    text = b"a\0" * 75

    def read(fmt, limit=1000):
        data = text if fmt == 13 else b"p" * picture
        if len(data) > limit:
            raise ClipboardError("too much")
        return data

    monkeypatch.setattr(clipboard, "SAVE_MAX_BYTES", 1000)

    monkeypatch.setattr(clipboard, "_opened", lambda: contextlib.nullcontext(SimpleNamespace(written=0)))
    monkeypatch.setattr(clipboard, "sequence_number", lambda: 7)
    monkeypatch.setattr(clipboard, "_worth_saving", lambda: list(order))
    monkeypatch.setattr(clipboard, "_read", read)
    saved = clipboard.save()
    assert saved.formats == ((13, text),) and saved.sequence == 7


def test_closing_stops_typing_and_keeps_the_rest(desktop, monkeypatch):
    deliverer = Deliverer(True)
    typed = remote_typing(desktop, monkeypatch, lambda count: count == 15 and deliverer.stop())
    assert deliverer.deliver("z" * 40, JUMP) == Outcome("copied", "partial")
    assert len(typed) == 15 and desktop.clip == "z" * 25


def test_a_copy_made_while_waiting_for_the_keys_is_kept(desktop, monkeypatch):
    desktop.down = {0x11}
    desktop.at(1, lambda: desktop.down.clear() or desktop.copy("from the user"))
    monkeypatch.setattr(keys, "send_copy", lambda: pytest.fail("copied over it"))
    assert context.copy_selection(EDITOR) is None and desktop.clip == "from the user"


def test_reading_a_selection_keeps_a_copied_picture(desktop, monkeypatch):
    monkeypatch.setattr(keys, "send_copy", lambda: desktop.copy("the selection"))
    assert context.copy_selection(EDITOR) == "the selection"
    assert desktop.clip == IMAGE


def test_no_copy_keys_if_the_window_changes_while_the_clipboard_is_saved(desktop, monkeypatch):
    def slow_save():
        desktop.front = OTHER.hwnd
        return IMAGE

    monkeypatch.setattr(clipboard, "save", slow_save)
    monkeypatch.setattr(keys, "send_copy", lambda: pytest.fail("Ctrl+C sent to another window"))
    assert context.copy_selection(EDITOR) is None


def test_reading_an_empty_selection_leaves_the_clipboard_alone(desktop, monkeypatch):
    monkeypatch.setattr(keys, "send_copy", lambda: None)
    assert context.copy_selection(EDITOR) is None
    assert desktop.sequence == 1


def test_administrator_check_on_real_processes(monkeypatch):
    def app(pid):
        return ForegroundApp(1, pid, "", "", "")

    assert not context.is_elevated(app(os.getpid()))
    assert not context.is_elevated(app(0xFFFFFFF0))  # no such process
    monkeypatch.setattr(context, "_own_integrity", lambda: 0)  # as if we ran below everything else
    assert context.is_elevated(app(os.getpid()))


def test_a_refused_administrator_check_counts_as_administrator(monkeypatch):
    def refuse(pid):
        raise PermissionError

    monkeypatch.setattr(context, "_integrity", refuse)
    assert context.is_elevated(EDITOR)


def test_a_copy_between_two_looks_is_not_taken_for_the_selection(desktop, monkeypatch):
    monkeypatch.setattr(keys, "send_copy", lambda: desktop.copy("the selection"))
    look = clipboard.sequence_number
    looks = []

    def sequence_number():
        looks.append(number := look())
        if number == 2 and looks.count(2) == 1:  # right after the copy was noticed
            desktop.copy("from elsewhere")
        return number

    monkeypatch.setattr(clipboard, "sequence_number", sequence_number)
    assert context.copy_selection(EDITOR) is None and desktop.clip == "from elsewhere"


@pytest.mark.parametrize("app", [EDITOR, JUMP])
def test_closing_just_before_the_paste_leaves_the_text_to_the_user(desktop, app):
    desktop.front = app.hwnd
    deliverer = Deliverer(True)
    desktop.at(0.01, deliverer.stop)
    text = "caf\u00e9"  # cannot be typed into the remote desktop, so it is pasted there too
    assert deliverer.deliver(text, app) == Outcome("copied", "keys")
    assert desktop.pasted == [] and desktop.clip == text


def test_half_typed_text_that_cannot_be_copied_is_not_a_plain_failure(desktop, monkeypatch):
    def lock(count):
        if count == 5:
            desktop.keyboard_blocked = desktop.locked = True

    remote_typing(desktop, monkeypatch, lock)
    assert Deliverer(True).deliver("z" * 20, JUMP) == Outcome("copied", "half")


def test_leaving_the_text_does_not_wait_for_whoever_copied_last(desktop, monkeypatch):
    monkeypatch.setattr(desktop, "read_text", lambda: pytest.fail("read the clipboard"), raising=False)
    monkeypatch.setattr(clipboard, "read_text", lambda: pytest.fail("read the clipboard"))
    assert Deliverer(restore=False).deliver("text", None) == Outcome("copied", "window")
    assert desktop.clip == "text"


def test_a_number_that_reading_the_clipboard_raised_is_not_a_new_copy(desktop, monkeypatch):
    def save():  # the owner supplies what it copied only now
        desktop.sequence += 1
        return Snapshot(IMAGE.formats, desktop.sequence)

    monkeypatch.setattr(clipboard, "save", save)
    monkeypatch.setattr(keys, "send_copy", lambda: desktop.copy("the selection"))
    assert context.copy_selection(EDITOR) == "the selection"


def test_a_copy_right_after_ours_is_not_taken_for_ours(desktop, monkeypatch):
    write = desktop.write_text

    def raced(text, private=True, expected=0):  # the first time, another program writes before we know our number
        write(text, private)
        if desktop.clip == "dictated" and not raced.done:
            raced.done = True
            desktop.copy("someone else's")
            desktop.front = OTHER.hwnd
            return 0
        return desktop.sequence

    raced.done = False
    monkeypatch.setattr(clipboard, "write_text", raced)
    assert Deliverer(restore=True).deliver("dictated", EDITOR).how == "copied"
    assert desktop.clip == "dictated"


@pytest.mark.parametrize("times", [1, 100])
def test_copied_is_only_said_when_it_is(desktop, monkeypatch, times):
    left = [times]

    def raced(text, private=True, expected=0):
        desktop.write_text(text, private)
        if left[0]:
            left[0] -= 1
            desktop.copy("someone else's")
            return 0
        return desktop.sequence

    monkeypatch.setattr(clipboard, "write_text", raced)
    outcome = Deliverer(restore=False).deliver("dictated", None)
    if times == 1:
        assert outcome == Outcome("copied", "window") and desktop.clip == "dictated"
    else:
        assert outcome == Outcome("copied", "failed")


def test_a_clipboard_manager_that_takes_over_the_same_text_is_fine(desktop, monkeypatch):
    monkeypatch.setattr(clipboard, "write_text", lambda text, private=True: desktop.write_text(text, private) and 0)
    assert Deliverer(restore=False).deliver("dictated", None) == Outcome("copied", "window")
