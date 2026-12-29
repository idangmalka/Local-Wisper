"""The pill's behaviour, with a fake window, screen, mouse and clock."""

import json
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from local_wisper import overlay as ov
from local_wisper import lmstudio, pill_draw
from local_wisper.stt import NOT_ANSWERING

SCREEN = (0, 0, 1920, 1040)
SAID = "So I was thinking we could move the review to Thursday because the numbers only land on Wednesday night."


class FakeWindow:
    """Keeps what would be on the screen."""

    def __init__(self, width, height, on_message):
        self.send, self.frames, self.visible, self.box, self.image = on_message, 0, False, None, None
        self.broken = False

    def present(self, frame, box, opacity, at=(0, 0)):
        if self.broken:
            raise OSError("device lost")
        self.frames += 1
        if frame.size == box[2:]:
            self.image = frame.copy()
        else:  # only a part of the same window
            assert self.box[2:] == box[2:]
            self.image.paste(frame, at)
        self.box, self.opacity = box, opacity

    def show(self, visible):
        self.visible = visible

    def move(self, x, y):
        self.box = (x, y, *self.box[2:])

    def wake(self): ...
    def raise_to_top(self): ...
    def capture(self, on): ...
    def watch_leave(self): ...
    def set_cursor(self, moving): ...


class Pill:
    """An overlay whose time and mouse are driven by the test."""

    def __init__(self, monkeypatch, tmp_path, mode="always", motion=True):
        self.level, self.clicked, self.cursor, self.now = 0.0, [], (5, 5), 1000.0
        monkeypatch.setattr(ov, "_Window", FakeWindow)
        monkeypatch.setattr(ov, "_scale", lambda: 1.0)
        monkeypatch.setattr(ov, "_animations_on", lambda: motion)
        monkeypatch.setattr(ov, "_work_area", lambda point=None: SCREEN)
        monkeypatch.setattr(ov, "_cursor", lambda: self.cursor)
        monkeypatch.setattr(ov, "_POSITION_FILE", tmp_path / "pill.json")
        monkeypatch.setattr(ov, "time", SimpleNamespace(monotonic=lambda: self.now))
        self.o = ov.Overlay(mode, lambda: self.level, self.clicked.append)
        self.win = self.o._win
        if self.win:
            self.run(0)

    def run(self, seconds):
        """Let time pass as the real loop does: only step when the pill asked for it."""
        end = self.now + seconds
        while True:
            if self.o._q.empty() and self.o._due > end:
                break
            if self.o._q.empty():
                self.now = max(self.now, self.o._due)
            self.o._due = self.o._step(self.now)
        self.now = end
        return self

    @property
    def view(self):
        return self.o._view

    def texts(self):
        return [part for item in self.o._items.values() if item.alpha.end for part in item.seg[1:]
                if isinstance(part, str)]

    def size(self):
        return round(self.o._pill_w.at(self.now)), round(self.o._pill_h.at(self.now))

    def centre(self):
        o = self.o
        return round(o._origin[0] + o._pill_cx()), round(o._origin[1] + o._pill_centre_y())

    def point(self, x, y, msg=0x0200):
        self.cursor = (x, y)
        dx, dy = x - self.win.box[0], y - self.win.box[1]
        return self.win.send(msg, 0, (dy & 0xFFFF) << 16 | (dx & 0xFFFF))

    def button(self, action):
        self.run(0.4)
        for seg, x, width in self.o._spans:
            if seg[:2] == ("button", action):
                return round(self.o._origin[0] + x + width / 2), self.centre()[1]
        raise AssertionError(f"no {action} button")

    def click(self, action):
        x, y = self.button(action)
        before = set(threading.enumerate())
        self.point(x, y)
        self.point(x, y, 0x0201)
        self.point(x, y, 0x0202)
        for thread in set(threading.enumerate()) - before:
            thread.join(1)

    def has(self, colour, tolerance=12):
        pixels = self.win.image.convert("RGB").get_flattened_data()
        return any(max(abs(a - b) for a, b in zip(p, colour)) <= tolerance for p in pixels)


@pytest.fixture
def make(monkeypatch, tmp_path):
    return lambda **options: Pill(monkeypatch, tmp_path, **options)


@pytest.fixture
def pill(make):
    return make()


# --- states ---

def test_a_dictation_from_key_to_tick(pill):
    pill.o.arming()
    assert pill.run(0.3).view == "arming"
    pill.o.recording()
    pill.level = 0.2
    assert pill.run(1).view == "recording"
    pill.o.working("Transcribing")
    assert pill.run(0.5).view == "working"
    pill.o.done()
    pill.o.idle()  # the app goes idle right away; the tick still gets its time
    assert pill.run(0.5).view == "done"
    assert pill.has(pill_draw.GREEN)
    assert pill.run(0.3).view == "idle"
    assert pill.run(0.3).size() == (46, 8)


def test_the_first_frame_after_a_call_already_moves(pill):
    pill.run(1)
    frames, width = pill.win.frames, pill.win.box[2]
    pill.o.arming()
    pill.run(0)
    assert pill.win.frames == frames + 1
    assert pill.win.box[2] > width


def test_the_pill_does_not_resize_between_listening_and_working(pill):
    pill.o.arming()
    pill.run(0.5)
    size = pill.size()
    for change in (pill.o.recording, lambda: pill.o.working("Transcribing"), lambda: pill.o.working("Polishing")):
        change()
        for _ in range(30):
            assert pill.run(1 / 60).size() == size


def test_working_says_what_it_does_only_when_it_takes_long(pill):
    pill.o.working("Transcribing")
    assert pill.run(1.4).texts() == []
    assert pill.run(0.2).texts() == ["Transcribing"]
    width = pill.run(0.5).size()[0]
    pill.o.working("Polish")
    assert pill.run(0.5).texts() == ["Polish"]
    assert pill.size()[0] == width


@pytest.mark.parametrize("show, seconds, view", [
    (lambda o: o.done(), 0.7, "done"),
    (lambda o: o.notice("nothing", "Didn't catch that"), 1.6, "notice"),
    (lambda o: o.notice("copied", "Copied", "press Ctrl+V to paste", seconds=4), 4, "notice"),
    (lambda o: o.error("Speech engine isn't answering"), 4, "error"),
])
def test_messages_end_by_themselves_and_not_before(pill, show, seconds, view):
    show(pill.o)
    pill.run(0.1)
    pill.o.idle()
    assert pill.run(seconds - 0.2).view == view
    assert pill.run(0.2).view == "idle"


def test_a_message_goes_back_to_the_meeting(pill):
    pill.o.set_meeting(pill.now)
    pill.o.notice("info", "Undone")
    assert pill.run(1).view == "notice"
    assert pill.run(1).view == "meeting"


def test_a_new_recording_replaces_a_message_at_once(pill):
    pill.o.error("Speech engine isn't answering")
    pill.run(0.5)
    pill.o.recording()
    assert pill.run(0).view == "recording"
    pill.o.idle()
    assert pill.run(0.1).view == "idle"


def test_a_tick_does_not_wipe_out_a_message(pill):
    pill.o.working()
    pill.o.notice("offline", "Pasted without clean-up")
    pill.o.done()
    assert pill.run(1.5).view == "notice"


def test_a_new_recording_does_not_start_in_the_amber_of_the_last(pill):
    pill.o.recording()
    pill.run(3)
    pill.o.idle()
    pill.run(1)
    pill.o.recording()
    pill.run(0)
    assert pill.o._tint[:3] == pill_draw.WHITE


def test_messages_wait_until_a_recording_and_its_work_are_through(pill):
    pill.o.recording()
    pill.run(0.5)
    pill.o.error("Speech engine isn't answering", retry=True)
    pill.o.notice("info", "Undone")  # must not push the error out
    pill.o.done()
    assert pill.run(6).view == "recording"
    pill.o.working()
    assert pill.run(6).view == "working"
    pill.o.done()
    assert pill.run(0.5).view == "done"
    assert pill.run(0.5).view == "error"
    assert "Retry" in pill.texts()
    assert pill.run(4).view == "idle"


def test_a_waiting_message_is_shown_after_a_cancel(pill):
    pill.o.recording()
    pill.o.notice("offline", "Pasted without clean-up")
    pill.run(1)
    pill.o.idle()
    assert pill.run(0.1).view == "notice"


def test_ask_and_lock_survive_the_microphone_opening(pill):
    pill.o.arming()
    pill.o.set_ask()
    pill.o.hands_free()
    pill.o.recording()
    pill.run(0.5)
    assert "Ask Claude" in pill.texts() and {"cancel", "stop"} <= set(pill.texts())
    pill.o.idle()
    pill.o.recording()
    assert pill.run(0.5).texts() == []


# --- the voice ---

def test_bars_follow_the_voice_and_rest_when_it_stops(pill):
    pill.o.recording()
    pill.level = 0.25
    loud = max(pill.run(0.5).o._bars)
    pill.level = 0.02
    quiet = max(pill.run(1).o._bars)
    pill.level = 0.0
    assert loud > 0.8 > 0.4 > quiet > 0.1 > max(pill.run(1).o._bars)


def test_a_sound_moves_outward_from_the_middle_bar(pill):
    pill.o.recording()
    pill.run(0.2)
    pill.level = 0.3
    bars = pill.run(0.05).o._bars
    assert bars[4] > 0.5 and bars[0] == bars[8] == 0


def test_a_dead_microphone_shows_amber_until_there_is_sound(pill):
    pill.o.recording()
    pill.run(1.3)
    assert not pill.has(pill_draw.AMBER)
    pill.run(1)
    assert pill.has(pill_draw.AMBER)
    pill.level = 0.1
    pill.run(0.5)
    pill.level = 0.0
    pill.run(3)  # a pause after speaking is no fault
    assert not pill.has(pill_draw.AMBER)


# --- mouse ---

def test_hover_opens_the_menu_and_a_click_is_reported(pill):
    pill.point(*pill.centre())
    assert pill.run(0.4).view == "menu"
    pill.click("dictate")
    assert pill.clicked == ["dictate"]
    pill.cursor = (5, 5)
    pill.win.send(0x02A3, 0, 0)
    assert pill.run(0.4).view == "idle"


def test_an_error_stays_while_the_mouse_is_on_it(pill):
    pill.o.error("Speech engine isn't answering", retry=True)
    pill.point(*pill.button("retry"))
    assert pill.run(20).view == "error"
    pill.cursor = (5, 5)  # without a leave message, which Windows can miss
    assert pill.run(1).view == "idle"


def test_a_double_click_on_retry_retries_once(pill):
    pill.o.error("Speech engine isn't answering", retry=True)
    x, y = pill.button("retry")
    pill.click("retry")
    pill.run(0.05)
    pill.point(x, y, 0x0201)
    pill.point(x, y, 0x0202)
    time.sleep(0.02)
    assert pill.clicked == ["retry"]


def test_a_button_that_appears_under_a_pressed_mouse_is_not_clicked(pill):
    pill.point(*pill.centre())
    x, y = pill.button("dictate")
    pill.cursor = (5, 5)
    assert pill.run(1).view == "idle"
    pill.o.working("Transcribing")
    pill.run(0.5)
    pill.point(x, y)
    pill.point(x, y, 0x0201)
    pill.o.idle()
    assert pill.run(0.4).view == "menu" and pill.o._hit() == "dictate"
    pill.point(x, y, 0x0202)
    time.sleep(0.02)
    assert pill.clicked == []


def test_a_press_that_windows_takes_away_does_not_leave_the_pill_stuck_to_the_mouse(pill):
    x, y = home = pill.centre()
    pill.point(x, y)
    pill.point(x, y, 0x0201)
    pill.point(x - 300, y - 300)
    pill.win.send(0x0215, 0, 0)
    pill.run(1)
    pill.point(x - 100, y - 100)
    pill.cursor = (5, 5)
    pill.run(1)
    assert pill.centre() == home and pill.view == "idle"


@pytest.mark.parametrize("setup, action", [
    (lambda p: p.o.recording(manual=True), "stop"),
    (lambda p: p.o.recording(manual=True), "cancel"),
    (lambda p: p.o.offer("Zoom", 20), "take_notes"),
    (lambda p: p.o.offer("Zoom", 20), "dismiss_offer"),
])
def test_buttons(pill, setup, action):
    setup(pill)
    pill.click(action)
    assert pill.clicked == [action]


def test_meeting_menu_opens_on_hover(pill):
    pill.o.set_meeting(pill.now - 65)
    assert pill.run(0.5).texts() == ["01:05"]
    pill.point(*pill.centre())
    pill.click("stop_meeting")
    assert pill.clicked == ["stop_meeting"]


def test_the_meeting_clock_keeps_saying_which_side_is_missing(pill):
    pill.o.set_meeting(pill.now - 65)
    pill.o.meeting_lost("No microphone")
    pill.o.error("Your microphone isn't being recorded")
    assert pill.run(1).texts() == ["error", "Your microphone isn't being recorded"]
    assert pill.run(4).texts() == ["01:10", "No microphone"] and pill.has(pill_draw.AMBER)
    pill.point(*pill.centre())
    assert pill.run(0.5).texts() == ["01:10", "No microphone", "open_meeting", "", "Open", "stop_meeting", "stop", "Stop"]
    pill.click("stop_meeting")
    assert pill.clicked == ["stop_meeting"]
    pill.o.set_meeting(None)
    pill.o.set_meeting(pill.now)  # the next meeting has both again
    assert "No microphone" not in pill.run(0.5).texts()


def test_a_long_microphone_name_leaves_room_for_why_it_is_named(pill):
    name = "Recording Headset Microphone (Jabra Evolve2 65 Flex with a very long name)"
    pill.o.error(name, detail="not the one you chose")
    assert pill.run(1).texts() == ["error", name, "not the one you chose"]
    text, detail = (pill.o._paint.label_font.getlength("Recording Microphone (Realtek(R) Audio)"),
                    pill.o._paint.label_font.getlength("not the one you chose"))
    assert text / pill.o._s < 330 and detail / pill.o._s < 170  # so neither is cut off


def test_clicks_never_take_focus(pill):
    assert pill.win.send(0x0021, 0, 0) == 3


def test_drag_snaps_to_the_nearest_spot_and_is_remembered(pill, make):
    pill.run(0.5)
    x, y = pill.centre()
    pill.point(x, y)
    pill.point(x, y, 0x0201)
    pill.point(1800, 60)
    assert max(abs(a - b) for a, b in zip(pill.centre(), (1800, 60))) <= 2
    pill.point(1800, 60, 0x0202)
    assert pill.clicked == []
    pill.cursor = (5, 5)
    pill.run(1)
    assert pill.centre() == (1920 - 14 - 23, 14 + 4)
    assert json.loads(ov._POSITION_FILE.read_text())["spot"] == "top-right"
    assert make().centre() == pill.centre()
    pill.o.reset_position()
    pill.run(0.1)
    assert pill.centre() == (960, 1040 - 14 - 4)
    assert not ov._POSITION_FILE.exists()


def test_spot_for():
    assert ov.spot_for((10, 10), SCREEN) == "top-left"
    assert ov.spot_for((960, 1000), SCREEN) == "bottom-centre"
    assert ov.spot_for((5000, 600), SCREEN) == "bottom-right"


# --- offers, modes and cost ---

def test_an_offer_hides_itself(pill):
    pill.o.offer("Zoom", 5)
    assert pill.run(4).view == "offer"
    assert "Zoom call" in pill.texts()
    assert pill.run(1.5).view == "idle"
    pill.o.offer("Zoom", 5)
    pill.run(1)
    pill.o.clear_offer()
    assert pill.run(0.1).view == "idle"


def test_only_an_offer_that_runs_out_counts_as_ignored(pill):
    ignored = []
    pill.o.offer("Zoom", 5, on_expired=lambda: ignored.append("Zoom"))
    pill.run(4)
    pill.o.clear_offer()  # its call ended, or it was answered
    pill.run(10)
    assert ignored == []
    pill.o.offer("Teams", 5, on_expired=lambda: ignored.append("Teams"))
    assert pill.run(4.5).view == "offer" and ignored == []
    assert pill.run(10).view == "idle" and ignored == ["Teams"]


def test_an_offer_does_not_run_out_behind_a_dictation(pill):
    pill.o.recording()
    pill.run(1)
    pill.o.offer("Zoom", 20)
    assert pill.run(60).view == "recording"
    pill.o.idle()
    assert pill.run(19).view == "offer"
    pill.o.recording()  # another dictation just before it runs out
    pill.run(30)
    pill.o.idle()
    assert pill.run(19).view == "offer" and pill.run(1.5).view == "idle"


def test_an_offer_behind_a_dictation_goes_away_with_its_call(pill):
    pill.o.recording()
    pill.o.offer("Zoom", 20)
    pill.run(5)
    pill.o.clear_offer()
    pill.o.idle()
    assert pill.run(1).view == "idle"


@pytest.mark.parametrize("ending", [dict(writing=True), {}], ids=["notes", "over"])
def test_a_meeting_warning_does_not_come_after_the_meeting(pill, ending):
    pill.o.recording()
    pill.o.set_meeting(pill.now)
    pill.o.error("Recording Desk microphone", detail="not the one you chose", meeting=True)
    pill.run(1)
    pill.o.set_meeting(None, **ending)
    pill.run(1)
    pill.o.idle()
    assert pill.run(1).view == ("writing" if ending else "idle")


def test_a_meeting_warning_goes_if_dictation_and_meeting_end_before_the_pill_draws(pill):
    pill.o.recording()
    pill.o.set_meeting(pill.now)
    pill.o.error("Recording Desk microphone", meeting=True)
    pill.run(1)
    pill.o.idle()
    pill.o.set_meeting(None)
    assert pill.run(0.1).view == "idle"


def test_a_meeting_warning_waits_for_a_dictation_and_other_errors_outlive_the_meeting(pill):
    pill.o.set_meeting(pill.now)
    for meeting in (True, False):
        pill.o.recording()
        pill.o.error("A message", meeting=meeting)
        if not meeting:
            pill.o.set_meeting(None)
        pill.run(1)
        pill.o.idle()
        assert pill.run(1).texts() == ["error", "A message"]
        pill.run(5)


def test_mode_active_only_shows_the_pill_while_in_use(make):
    pill = make(mode="active")
    assert not pill.win.visible
    pill.o.recording()
    assert pill.run(0.1).win.visible
    pill.o.idle()
    assert not pill.run(0.5).win.visible


def test_mode_off_has_no_window_and_still_quits(make):
    off = make(mode="off")
    assert off.win is None
    off.o.recording()
    off.o.error("Speech engine isn't answering")
    loop = threading.Thread(target=off.o.run)
    loop.start()
    off.o.quit()
    loop.join(2)
    assert not loop.is_alive()


def test_idle_costs_nothing(pill):
    pill.run(1)
    frames = pill.win.frames
    assert pill.o._due == float("inf")
    assert pill.run(100).win.frames == frames


def test_an_active_pill_draws_sixty_frames_and_a_meeting_at_most_ten(pill):
    pill.o.recording()
    pill.run(1)
    frames = pill.win.frames
    assert 58 <= pill.run(1).win.frames - frames <= 61
    pill.o.idle()
    pill.o.set_meeting(pill.now)
    pill.run(1)
    frames = pill.win.frames
    assert pill.run(10).win.frames - frames <= 110  # the clock itself adds one a second


def test_a_drawing_error_is_logged_and_the_pill_recovers(pill, caplog):
    pill.win.broken = True
    pill.o.recording()
    for _ in range(20):
        pill.o._due = pill.o._safe_step(pill.now)
        pill.now = pill.o._due
    assert len(caplog.records) == 1
    pill.win.broken, frames = False, pill.win.frames
    assert pill.run(0.5).view == "recording"
    assert pill.win.frames > frames


def test_no_movement_when_windows_animations_are_off(make):
    pill = make(motion=False)
    pill.o.working("Transcribing")
    assert pill.run(0).size() == (91, 36)
    frames = pill.win.frames
    pill.run(1)
    assert pill.win.frames - frames <= 1
    assert pill.run(0.6).texts() == ["Transcribing"]


# --- live text ---

def places(card):
    """Line and x position of every word."""
    out, space = [], card._space
    for row, line in enumerate(card.lines):
        x = 0.0
        for word in line:
            out.append((word.text, row, round(x)))
            x += card._p.word_width(word.text) + space
    return out


@pytest.fixture
def card():
    return pill_draw.Card(pill_draw.Painter(1.0))


def test_words_stay_where_they_are_while_more_arrive(card):
    words, before = SAID.split(), []
    for n in range(1, len(words) + 1):
        card.set_text(" ".join(words[:n]), n)
        now = places(card)
        assert now[:len(before)] == before
        before = now
    assert len(card.lines) > 1


def test_a_corrected_word_is_replaced_in_place(card):
    card.set_text(SAID, 0)
    before = places(card)
    card.set_text(SAID.replace("Thursday", "Tuesday"), 5)
    after = places(card)
    at = SAID.split().index("Thursday")
    assert after[at][0] == "Tuesday" and after[at][1:] == before[at][1:]
    assert after[:at] == before[:at]
    assert [p[1] for p in after] == [p[1] for p in before]  # nobody changed line
    assert [w.text for line in card.lines for w in line if w.born == 5] == ["Tuesday"]


def test_lines_stay_when_the_start_of_a_long_text_drops_away(card):
    card.set_text(SAID, 0)
    kept = [[w.text for w in line] for line in card.lines][1:]
    card.set_text(" ".join(SAID.split()[2:] + ["Then", "more"]), 1)
    lines = [[w.text for w in line] for line in card.lines]
    assert lines[1:1 + len(kept) - 1] == kept[:-1]
    assert sum(lines, []) == SAID.split()[2:] + ["Then", "more"]


def test_what_replaces_the_start_of_a_line_stays_on_that_line(card):
    card.set_text(SAID, 0)
    first, second = (w.text for w in card.lines[1][:2])
    card.set_text(SAID.replace(f"{first} {second}", "Monday"), 1)
    assert card.lines[1][0].text == "Monday"


def test_shown_lines_stay_still_when_a_long_text_loses_its_start(pill):
    words = [f"word{i}" for i in range(60)]
    pill.o.recording()
    pill.o.set_text(" ".join(words))
    pill.run(1)

    def bottom():
        return pill.o._card_lines.at(pill.now) - len(pill.o._card.lines)
    before = len(pill.o._card.lines)
    for dropped in range(1, 20):
        pill.o.set_text(" ".join(words[dropped:]))
        pill.run(0)
        assert bottom() == 0
        pill.run(0.5)
    assert len(pill.o._card.lines) < before


def test_the_card_keeps_its_width_and_grows_to_three_lines(pill):
    pill.o.recording()
    pill.o.set_text("So")
    pill.run(0.5)
    one = pill.win.box
    pill.o.set_text(SAID)
    pill.run(0.03)
    halfway = pill.win.box
    pill.run(0.4)
    full = pill.win.box
    pill.o.set_text(" ".join([SAID] * 5))
    pill.run(0.5)
    assert one[2] == full[2] == pill.win.box[2] == 420 + 44
    assert one[3] < halfway[3] < full[3] == pill.win.box[3]
    assert pill.win.box[3] == 22 + 24 + 3 * 23 + 10 + 36 + 22


def test_live_text_goes_away_with_the_tick_and_is_not_shown_again(pill):
    pill.o.recording()
    pill.o.set_text(SAID)
    pill.run(0.5)
    pill.o.working("Transcribing")
    assert pill.run(0.5).win.box[2] == 464
    pill.o.done()
    assert pill.run(0.5).win.box[2] < 100
    pill.o.recording()
    assert pill.run(0.5).win.box[2] < 200


def test_blank_text_shows_no_card(pill):
    pill.o.recording()
    pill.o.set_text("  \n ")
    assert pill.run(0.5).win.box[2] == 91 + 44


def test_right_to_left_text_has_one_direction_and_starts_at_the_right(card):
    card.set_text("WhatsApp " + "\u05e9\u05dc\u05d5\u05dd " * 3, 0)
    assert card.rtl
    image = card.render(1, 10)
    ink = image.convert("L").point(lambda v: 255 if v > 150 else 0).crop((40, 34, image.width - 40, 57))
    left, _, right, _ = ink.getbbox()
    assert ink.width - right < 5 < 100 < left
    card.clear()
    card.set_text("I said \u05e9\u05dc\u05d5\u05dd to him", 0)
    assert not card.rtl
    assert isinstance(card.render(1, 10), Image.Image)


def test_long_messages_are_shortened_to_fit(pill):
    pill.o.error("word " * 60, retry=True)
    pill.run(0.5)
    assert pill.win.box[2] <= 620


# --- threads ---

def test_calls_from_many_threads_all_arrive(pill):
    threads = [threading.Thread(target=lambda: [pill.o.set_text(f"{i}") for i in range(50)]) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    pill.o.recording()
    pill.run(0)
    assert pill.view == "recording" and pill.o._q.empty()


def test_the_real_window_wakes_at_once_and_waits_no_longer_than_asked():
    """The window exists but is never shown."""
    window = ov._Window(200, 100, lambda msg, wparam, lparam: None)
    try:
        window.present(Image.new("RGBA", (80, 40), (255, 0, 0, 255)), (-30000, -30000, 80, 40), 1.0)
        assert window._pixels[39, 79].tolist() == [0, 0, 255, 255]
        window.pump()
        threading.Timer(0.05, window.wake).start()
        begin = time.perf_counter()
        window.wait(float("inf"))
        assert time.perf_counter() - begin < 0.5
        begin = time.perf_counter()
        window.wait(0.02)
        assert 0.015 < time.perf_counter() - begin < 0.5
        window.wake()  # between two waits: must not get lost
        begin = time.perf_counter()
        window.wait(0.9)
        assert time.perf_counter() - begin < 0.5
    finally:
        window.close()


@pytest.mark.parametrize("scale", [1.0, 1.25, 1.5, 1.75, 2.0, 3.0])
@pytest.mark.parametrize("kind, text", [
    ("text", "Pasted without clean-up. Mac key missing"), ("detail", "Add it in Settings"),
    ("text", "Pasted without clean-up. Mac key refused"), ("detail", "Check it in Settings"),
    ("text", lmstudio.NO_KEY), ("text", lmstudio.BAD_KEY), ("text", lmstudio.NO_ANSWER),
    ("text", "Windows blocks pasting here"), ("detail", "press Ctrl+V to paste"), ("detail", "pasted what was heard"),
    ("text", "Only part was typed. It's all in Copy last result"), ("text", "Couldn't paste. It's in Copy last result"),
    ("text", "That was too long for the clean-up model"), ("text", "That selection is too long to edit"),
    ("detail", "right-click the tray icon"), ("text", NOT_ANSWERING),
])
def test_what_the_app_says_fits_on_the_pill(scale, kind, text):
    font = pill_draw.Painter(scale).label_font
    assert pill_draw.shorten(text, font, ov._TEXT_LIMIT[kind] * scale) == text


def test_a_message_that_work_replaces_at_once_is_shown_afterwards(pill):
    pill.o.working()
    pill.run(0.5)
    pill.o.error("Speech engine isn't answering", retry=True)
    pill.o.working()  # another recording is still being worked on
    assert pill.run(1).view == "working"
    pill.o.done()
    assert pill.run(1).view == "error"
    pill.run(1)
    pill.o.working()  # Retry was clicked: the message has been seen
    pill.run(1)
    pill.o.done()
    assert pill.run(1).view == "idle"


def test_a_failure_that_is_tried_again_is_not_shown_again(pill):
    pill.o.recording()
    pill.o.error("Speech engine isn't answering", retry=True)  # waits for the recording to end
    pill.o.forget_retry()
    pill.o.idle()
    assert pill.run(0.5).view == "idle"
    pill.o.error("Speech engine isn't answering", retry=True)
    pill.o.forget_retry()  # Retry was clicked at once
    pill.o.working()
    pill.run(1)
    pill.o.done()
    assert pill.run(1).view != "error"
    pill.o.recording()
    pill.o.error("No microphone found")  # trying a recording again does not answer this one
    pill.o.forget_retry()
    pill.o.idle()
    assert pill.run(0.5).view == "error"


def test_a_waiting_copied_notice_can_be_dropped(pill):
    pill.o.recording()
    pill.o.notice("copied", "Copied", "press Ctrl+V to paste")
    pill.o.forget_copied()
    pill.o.idle()
    assert pill.run(0.5).view == "idle"
    pill.o.recording()
    pill.o.notice("offline", "Pasted without clean-up")
    pill.o.forget_copied()
    pill.o.idle()
    assert pill.run(0.1).view == "notice"
