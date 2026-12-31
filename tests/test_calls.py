"""Noticing calls, from Windows' list of apps that use the microphone to the offer on the pill and the saved meeting.
The time between two looks at that list is pretended, so nothing waits for the 30-second limit."""

import sys
from pathlib import Path

import pytest

from local_wisper import detect
from pretend import me, others, wait

ZOOM = r"C:\Program Files\Zoom\bin\Zoom.exe"
TEAMS = "MSTeams_8wekyb3d8bbwe"  # from the Microsoft Store
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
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
