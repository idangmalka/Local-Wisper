"""Noticing calls, from Windows' list of apps that use the microphone to the offer on the pill and the saved meeting.
The time between two looks at that list is pretended, so nothing waits for the 30-second limit."""

import sys
import threading
from pathlib import Path

import pytest

from local_wisper import detect
from pretend import me, others, wait

ZOOM = r"C:\Program Files\Zoom\bin\Zoom.exe"
TEAMS = "MSTeams_8wekyb3d8bbwe"  # from the Microsoft Store
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
SLACK = r"C:\Program Files\Slack\slack.exe"
RECORDER = r"C:\Program Files\Audacity\Audacity.exe"
LOOK = 3  # seconds between two looks
LIMIT = 30  # seconds without the microphone after which a call is over


@pytest.fixture
def m(meetings):
    return meetings(meeting_auto_detect=True)


def call(m, app=ZOOM):
    m.microphone_use.start(app)
    m.microphone_use.wait(LOOK)


def recording(m):
    live = m.window("state")["live"]
    return live is not None and live["status"] == "recording"


@pytest.mark.parametrize("caller, name", [(ZOOM, "Zoom"), (TEAMS, "Teams"), (CHROME, "Chrome")],
                         ids=["desktop app", "Store app", "browser"])
def test_a_call_is_offered_and_accepting_starts_a_meeting(m, caller, name):
    m.microphone_use.stop(caller)  # used before, but not now
    m.microphone_use.wait(LOOK)
    assert m.offered() == ""
    call(m, caller)
    assert m.offered() == name and m.app.played == ["offer"]
    assert not recording(m) and m.files() == []  # nothing is recorded without a yes
    m.app._on_action("take_notes")
    assert recording(m) and m.offered() == "" and m.pill() == ["recording"] and m.opened == [""]


def test_when_the_call_ends_the_recording_stops_and_the_meeting_is_saved(m):
    call(m)
    m.app._on_action("take_notes")
    times = m.room.play(others("good morning shall we begin"), me("yes the launch is on Monday"))
    m.microphone_use.stop(ZOOM)
    m.microphone_use.wait(LIMIT - LOOK)
    assert recording(m) and m.told == []
    m.microphone_use.wait(LOOK)
    wait(lambda: len(m.told) == 2, 10)
    assert sorted(m.told) == ["Meeting notes are ready",
                              "The Zoom call ended, so the recording stopped. Writing the notes now."]
    assert m.pill() == ["recording", "writing", "over"] and m.window("state")["live"] is None
    assert m.saved().startswith("# Launch planning\n")
    assert m.lines() == [(times[0], "Speaker 1", "good morning shall we begin"),
                         (times[1], "Me", "yes the launch is on Monday")]


def test_a_short_break_does_not_end_the_call(m):
    call(m)
    m.app._on_action("take_notes")
    for _ in range(3):  # together longer than the limit
        m.microphone_use.stop(ZOOM)
        m.microphone_use.wait(LIMIT - LOOK)
        m.microphone_use.start(ZOOM)
        m.microphone_use.wait(LOOK)
    assert recording(m) and m.told == [] and m.pill() == ["recording"]
    assert m.app.played.count("offer") == 1  # nor is it offered as a new call


def test_a_meeting_started_by_hand_before_the_call_goes_on_after_it(m):
    m.start()
    call(m)
    assert m.offered() == "" and "offer" not in m.app.played
    m.microphone_use.stop(ZOOM)
    m.microphone_use.wait(2 * LIMIT)
    assert recording(m) and m.told == []


def test_a_meeting_started_by_hand_during_the_call_goes_on_after_it(m):
    call(m)
    m.start()  # not with the button of the offer
    m.microphone_use.stop(ZOOM)
    m.microphone_use.wait(2 * LIMIT)
    assert recording(m) and m.told == []


def test_a_meeting_started_by_hand_after_the_offered_one_goes_on_after_the_call(m):
    call(m)
    m.app._on_action("take_notes")
    m.stop()
    m.start()
    count = len(m.told)
    m.microphone_use.stop(ZOOM)
    m.microphone_use.wait(2 * LIMIT)
    assert recording(m) and len(m.told) == count


def test_an_app_that_is_not_a_call_app_is_not_offered(m):
    call(m, RECORDER)
    call(m, "Microsoft.WindowsSoundRecorder_8wekyb3d8bbwe")
    m.microphone_use.wait(LIMIT)
    assert m.offered() == "" and m.app.played == []
    call(m)  # it was looking all the time
    assert m.offered() == "Zoom"


@pytest.mark.parametrize("program", ["python.exe", "pythonw.exe"])
def test_local_wisper_itself_is_not_offered(m, monkeypatch, program):
    """Not even if Python, which runs it, were a call app."""
    monkeypatch.setitem(detect.MEETING_EXES, program, "Python")
    for python in {sys.executable, sys._base_executable}:
        call(m, str(Path(python).resolve().with_name(program)))
    assert m.offered() == "" and m.app.played == []
    call(m, rf"C:\Another program\{program}")
    assert m.offered() == "Python"


def test_an_offer_that_was_not_accepted_goes_away_when_the_call_ends(m):
    call(m)
    m.microphone_use.stop(ZOOM)
    m.microphone_use.wait(LIMIT - LOOK)
    assert m.offered() == "Zoom"  # not taken back yet; the owner still sees it if the mouse is on the pill
    m.microphone_use.wait(LOOK)
    assert m.offered() == "" and m.files() == [] and m.told == []
    call(m)  # the next call is offered again
    assert m.offered() == "Zoom"


# --- a call that starts while the notes of the last meeting are written ---


@pytest.fixture
def writing(m, monkeypatch):
    """`writing()` stops the meeting and holds its notes back on the Mac; `writing.done()` lets them come."""
    gate, notes = threading.Event(), m.app.meeting_brain.meeting_notes

    def slow(*args, **more):
        assert gate.wait(20)
        return notes(*args, **more)

    monkeypatch.setattr(m.app.meeting_brain, "meeting_notes", slow)

    def stop():
        m.room.play(me("the launch is on Monday"))
        m.app._on_action("stop_meeting")
        assert m.window("state")["live"]["status"] == "writing"

    def done():
        gate.set()
        wait(lambda: m.app.meeting is None, 10)
        assert m.told[-1] == "Meeting notes are ready" and m.saved().startswith("# Launch planning\n")
        assert [text for _time, _who, text in m.lines()] == ["the launch is on Monday"]

    stop.done = done
    yield stop
    gate.set()


def test_a_call_that_starts_while_notes_are_written_is_offered_when_they_are_done(m, writing):
    call(m)
    m.app._on_action("take_notes")
    m.room.play(me("the launch is on Monday"))
    m.microphone_use.stop(ZOOM)
    m.microphone_use.wait(LIMIT)  # the end of the call stops the recording
    assert m.window("state")["live"]["status"] == "writing"
    call(m, TEAMS)
    m.microphone_use.wait(10 * LOOK)
    assert m.offered() == ""  # it could not be accepted yet
    writing.done()
    m.microphone_use.wait(LOOK)
    assert m.offered() == "Teams" and m.app.played.count("offer") == 2
    m.app._on_action("take_notes")
    assert recording(m)
    m.microphone_use.stop(TEAMS)  # and that recording belongs to that call
    m.microphone_use.wait(LIMIT)
    wait(lambda: m.app.meeting is None, 10)
    assert "The Teams call ended, so the recording stopped. Writing the notes now." in m.told


@pytest.mark.parametrize("again", [False, True], ids=["over", "only a short break"])
def test_a_call_that_is_over_when_the_notes_are_done_is_not_offered(m, writing, again):
    m.start()
    writing()
    call(m, TEAMS)
    m.microphone_use.stop(TEAMS)
    m.microphone_use.wait(LOOK)  # less than the 30 seconds after which a call has surely ended
    writing.done()
    m.microphone_use.wait(LOOK)
    assert m.offered() == "" and "offer" not in m.app.played
    if again:
        call(m, TEAMS)
        assert m.offered() == "Teams"
    else:
        m.microphone_use.wait(2 * LIMIT)
        assert m.offered() == "" and "offer" not in m.app.played


@pytest.mark.parametrize("looks", [1, 20])
def test_an_offer_that_was_turned_down_does_not_come_back_for_that_call(m, writing, looks):
    m.start()
    writing()
    call(m, TEAMS)
    writing.done()
    m.microphone_use.wait(LOOK)
    m.app._on_action("dismiss_offer")
    m.microphone_use.wait(looks * LOOK)
    m.microphone_use.stop(TEAMS)  # a short break
    m.microphone_use.wait(LOOK)
    call(m, TEAMS)
    assert m.offered() == "" and m.app.played.count("offer") == 1


def test_a_call_turned_down_before_a_meeting_is_not_offered_after_it(m, writing):
    call(m)
    m.app._on_action("dismiss_offer")
    m.start()
    writing()
    m.microphone_use.wait(LOOK)
    writing.done()
    m.microphone_use.wait(10 * LOOK)
    assert m.offered() == "" and m.app.played.count("offer") == 1


@pytest.mark.parametrize("began", ["from the offer", "by hand, before the call", "by hand, during the call"])
def test_the_recorded_call_itself_is_not_offered_after_its_notes(m, writing, began):
    if began == "by hand, before the call":
        m.start()
    call(m)
    if began == "from the offer":
        m.app._on_action("take_notes")
    elif began == "by hand, during the call":
        m.start()
    offers = m.app.played.count("offer")
    writing()  # the owner stops the recording, but the call goes on
    m.microphone_use.wait(LOOK)
    writing.done()
    m.microphone_use.wait(10 * LOOK)
    assert m.offered() == "" and m.app.played.count("offer") == offers


@pytest.mark.parametrize("looked", [True, False], ids=["while writing", "only after the notes"])
def test_a_call_in_another_app_within_30_seconds_is_a_new_call(m, writing, looked):
    """The owner hangs up, stops the recording by hand and goes straight to the next call."""
    call(m)
    m.app._on_action("take_notes")
    m.microphone_use.stop(ZOOM)
    writing()
    m.microphone_use.start(TEAMS)
    if looked:
        m.microphone_use.wait(LOOK)
        assert m.offered() == ""
    writing.done()
    m.microphone_use.wait(LOOK)
    assert m.offered() == "Teams"
    m.microphone_use.stop(TEAMS)
    m.microphone_use.wait(LIMIT)
    assert m.offered() == "" and not any("call ended" in message for message in m.told)


def both(m, first, second):
    """The second app starts to use the microphone before the first lets go of it."""
    m.microphone_use.start(second)
    m.microphone_use.wait(LOOK)
    m.microphone_use.stop(first)
    m.microphone_use.wait(LOOK)


@pytest.mark.parametrize("browser_before", [False, True], ids=["", "that was used in the recorded call"])
@pytest.mark.parametrize("began", ["from the offer", "by hand"])
def test_a_call_that_overlaps_the_last_one_is_offered(m, writing, began, browser_before):
    second = CHROME if browser_before else TEAMS
    call(m)
    m.app._on_action("take_notes" if began == "from the offer" else "meeting")
    if browser_before:
        call(m, CHROME)
        m.microphone_use.stop(CHROME)
        m.microphone_use.wait(600)
    offers = m.app.played.count("offer")
    writing()
    both(m, ZOOM, second)
    writing.done()
    m.microphone_use.wait(LOOK)
    assert m.offered() == ("Chrome" if browser_before else "Teams") and m.app.played.count("offer") == offers + 1


def test_of_two_calls_the_one_that_still_goes_on_is_offered(m, writing):
    m.start()
    writing()
    call(m, TEAMS)
    both(m, TEAMS, CHROME)
    writing.done()
    m.microphone_use.wait(LOOK)
    assert m.offered() == "Chrome" and m.app.played.count("offer") == 1


def test_an_offer_changes_to_the_call_that_still_goes_on(m):
    call(m)
    both(m, ZOOM, TEAMS)
    assert m.offered() == "Teams" and m.app.played.count("offer") == 2
    m.app._on_action("dismiss_offer")
    m.microphone_use.start(ZOOM)  # back after a moment, while the other goes on, and then alone
    m.microphone_use.wait(LOOK)
    m.microphone_use.stop(TEAMS)
    m.microphone_use.wait(LIMIT)
    assert m.offered() == "" and m.app.played.count("offer") == 2


@pytest.mark.parametrize("before", ["turned down", "took over from the recorded call"])
def test_a_browser_that_keeps_the_microphone_does_not_hide_the_next_call(m, writing, before):
    call(m, CHROME if before == "turned down" else ZOOM)
    if before == "turned down":
        m.app._on_action("dismiss_offer")
        m.start()
    else:
        m.app._on_action("take_notes")
        both(m, ZOOM, CHROME)
    m.microphone_use.wait(LOOK)
    writing()
    call(m, TEAMS)
    writing.done()
    m.microphone_use.wait(LOOK)
    assert m.offered() == "Teams" and m.app.played.count("offer") == 2
    m.app._on_action("dismiss_offer")
    m.microphone_use.wait(2 * LIMIT)
    assert m.offered() == "" and m.app.played.count("offer") == 2  # nor the browser again


@pytest.mark.parametrize("answer", ["ignored", "turned down"])
def test_a_browser_whose_offer_was_not_accepted_does_not_hide_the_next_call(m, answer):
    call(m, CHROME)
    assert m.offered() == "Chrome"
    if answer == "ignored":
        m.ignore_offer()
    else:
        m.app._on_action("dismiss_offer")
    m.microphone_use.wait(LOOK)
    assert m.offered() == ""
    call(m, TEAMS)
    assert m.offered() == "Teams"
    m.ignore_offer()
    m.microphone_use.wait(2 * LIMIT)
    assert m.offered() == "" and m.app.played.count("offer") == 2


def test_an_open_offer_is_not_replaced_while_its_call_goes_on(m):
    call(m)
    call(m, CHROME)
    m.microphone_use.wait(LIMIT)
    assert m.offered() == "Zoom" and m.app.played.count("offer") == 1


@pytest.mark.parametrize("browser", [False, True], ids=["alone", "with a browser in between"])
@pytest.mark.parametrize("away, offered_again", [(LIMIT - LOOK, False), (LIMIT, True)])
def test_a_call_that_was_turned_down_may_be_away_for_less_than_30_seconds(m, browser, away, offered_again):
    call(m)
    m.app._on_action("dismiss_offer")
    m.microphone_use.stop(ZOOM)
    m.microphone_use.wait(away - LOOK if browser else away)
    if browser:
        call(m, CHROME)
        m.app._on_action("dismiss_offer")
        m.microphone_use.stop(CHROME)
    call(m)  # so it is seen again after 30 seconds, or 33
    assert m.offered() == ("Zoom" if offered_again else "")


def test_a_call_that_was_turned_down_does_not_hide_another_one(m):
    call(m, SLACK)
    m.app._on_action("dismiss_offer")
    both(m, SLACK, TEAMS)
    call(m, SLACK)  # back after a moment
    call(m)
    assert m.offered() == "Teams"
    m.microphone_use.stop(TEAMS)
    m.microphone_use.wait(LOOK)
    assert m.offered() == "Zoom"


@pytest.mark.parametrize("began", ["from the offer", "by hand"])
def test_an_app_that_was_in_the_recorded_call_is_not_offered_when_it_stays(m, writing, began):
    call(m)
    m.app._on_action("take_notes" if began == "from the offer" else "meeting")
    call(m, CHROME)
    writing()
    m.microphone_use.stop(ZOOM)
    m.microphone_use.wait(LOOK)
    writing.done()
    m.microphone_use.wait(LIMIT)
    assert m.offered() == "" and m.app.played.count("offer") == 1


def test_a_recording_goes_on_through_an_overlap_and_ends_with_the_last_app(m):
    call(m)
    m.app._on_action("take_notes")
    m.room.play(me("the launch is on Monday"))
    both(m, ZOOM, TEAMS)
    m.microphone_use.wait(10 * LIMIT)
    assert recording(m) and m.told == []
    m.microphone_use.stop(TEAMS)
    m.microphone_use.wait(LIMIT - LOOK)
    assert recording(m)
    m.microphone_use.wait(LOOK)
    wait(lambda: len(m.told) == 2, 10)
    assert m.app.played.count("offer") == 1


def test_a_recording_accepted_just_as_another_app_takes_over_goes_on(m, monkeypatch):
    """The detector looked just before the recording began, and tells that the first app let go just after it."""
    call(m)
    ended = m.app.detector._on_end

    def late(*args):
        m.app._on_action("take_notes")
        ended(*args)

    monkeypatch.setattr(m.app.detector, "_on_end", late)
    both(m, ZOOM, TEAMS)
    monkeypatch.setattr(m.app.detector, "_on_end", ended)
    m.microphone_use.wait(LIMIT)
    assert recording(m) and m.told == []
    m.microphone_use.stop(TEAMS)
    m.microphone_use.wait(LIMIT)
    wait(lambda: not recording(m))


def test_a_call_that_was_turned_down_is_not_offered_again_after_another_app(m):
    call(m)
    m.app._on_action("dismiss_offer")
    m.microphone_use.stop(ZOOM)  # a short break, in which a browser uses the microphone
    call(m, CHROME)
    assert m.offered() == "Chrome"
    m.app._on_action("dismiss_offer")
    m.microphone_use.stop(CHROME)
    call(m)
    m.microphone_use.wait(LIMIT)
    assert m.offered() == "" and m.app.played.count("offer") == 2
    m.microphone_use.stop(ZOOM)
    m.microphone_use.wait(LIMIT)
    call(m)  # the next one is a new call
    assert m.offered() == "Zoom"


def test_a_call_in_the_first_app_after_a_long_one_in_another_is_a_new_call(m):
    call(m)
    m.app._on_action("dismiss_offer")
    m.microphone_use.stop(ZOOM)
    call(m, TEAMS)
    m.app._on_action("dismiss_offer")
    m.microphone_use.wait(LIMIT)
    m.microphone_use.stop(TEAMS)
    call(m)
    assert m.offered() == "Zoom" and m.app.played.count("offer") == 3


def test_another_app_during_a_recording_does_not_end_it(m):
    call(m)
    m.app._on_action("take_notes")
    m.microphone_use.stop(ZOOM)
    call(m, CHROME)
    m.microphone_use.wait(2 * LIMIT)
    assert recording(m) and m.told == [] and m.app.played.count("offer") == 1
