"""The microphone or the speakers stop being recorded in a meeting: what the owner sees, and what is saved."""

import re
import threading

import pytest

from local_wisper import app as app_module
from local_wisper import meeting as meeting_module
from pretend import me, others, wait

MIC = "Your microphone was not recorded from {}, so what you said after that is missing."
SPEAKERS = ('The speakers were not recorded from {}, so the other side may be missing after that, or be written down '
            'as "Me".')
SIDES = {  # side -> error on the pill, what stays beside the clock, sentence in the window and the file
    "microphone": ("Your microphone isn't being recorded", "No microphone", MIC),
    "speakers": ("The speakers aren't being recorded", "No speakers", SPEAKERS),
}
STOPPED = "The recording stopped: no microphone or speakers"
STOPPED_NOTE = ("Neither your microphone nor the speakers can be recorded, so the recording stopped. "
                "Writing the notes now.")
both = pytest.mark.parametrize("side", ["microphone", "speakers"])


def beside_the_clock(m):
    return [args[0] for name, args, _kwargs in m.app.overlay.calls if name == "meeting_lost"]


def since(m, sentence, earliest="10:00:00"):
    """The one sentence about a gap in the window during the meeting, checked, and its time."""
    [said] = m.window("state")["live"]["missing"]
    when = re.search(r"\d\d:\d\d:\d\d", said)[0]
    assert said == sentence.format(when) and earliest <= when
    return when


def is_told(m, side):
    message, label, _sentence = SIDES[side]
    wait(lambda: m.errors() == [message] and beside_the_clock(m) == [label])
    assert m.app.played.count("error") == 1 and m.told == []


@both
def test_a_side_that_stops_is_told_once_and_the_other_goes_on(meetings, side):
    m = meetings()
    m.start()
    theirs, mine = m.room.play(others("good morning shall we begin"), me("the launch is on Monday"))
    assert m.window("state")["live"]["missing"] == []
    m.room.unplug(side)
    is_told(m, side)
    sentence = SIDES[side][2]
    when = since(m, sentence, earliest=mine)
    # What was heard just before is written down too, and is on disk already, with the gap, in case of a crash.
    wait(lambda: ("on Monday" if side == "microphone" else "shall we begin") in m.saved())
    [path] = m.files()
    assert m.window("meeting", id=path.name)["missing"] == [sentence.format(when)]

    m.room.play((others if side == "microphone" else me)("then I tell the press"))
    assert m.pill() == ["recording"] and m.window("state")["live"]["status"] == "recording"
    is_told(m, side)  # still only once
    m.stop()
    said = {"Speaker 1": "good morning shall we begin", "Me": "the launch is on Monday"}
    said["Speaker 1" if side == "microphone" else "Me"] += " then I tell the press"
    lines = m.lines()
    assert {who: " ".join(text for _time, name, text in lines if name == who) for who in said} == said
    assert [lines[0][:2], lines[1][:2]] == [(theirs, "Speaker 1"), (mine, "Me")]
    assert m.told == ["Meeting notes are ready"]


@both
def test_the_saved_meeting_says_what_is_missing(meetings, side):
    m = meetings()
    m.start()
    m.room.play(others("good morning shall we begin"), me("the launch is on Monday"))
    m.room.unplug(side)
    is_told(m, side)
    gap = SIDES[side][2].format(since(m, SIDES[side][2]))
    assert gap in m.ask("meeting", id=m.window("state")["live"]["id"], question="What did I say?")
    m.stop()
    head = m.saved().partition("## Summary")[0]
    assert re.fullmatch(rf"# Launch planning\n\n_2026-03-02 10:00 · \d min_\n\n_{re.escape(gap)}_\n\n", head)
    assert m.mac.asked[-1].startswith(f"<transcript>\n{gap}\n\n**[")  # so the notes don't take silence for an answer
    [listed] = m.window("state")["meetings"]
    m.name(listed["id"], "Speaker 1", "Ann")
    shown = m.window("meeting", id=listed["id"])
    assert shown["missing"] == [gap] and shown["title"] == "Launch planning"
    assert shown["notes"] == "## Summary\n\nThe launch is on Monday."
    assert [entry["who"] for entry in shown["entries"]] == ["Ann", "Me"]
    assert gap in m.ask("meeting", id=listed["id"], question="What did I say?")


@pytest.mark.parametrize("problem", ["not there", "does not open"])
@both
def test_a_side_that_fails_right_at_the_start(meetings, monkeypatch, side, problem):
    m = meetings()
    m.room.unplugged = {side}
    if problem == "not there":  # else Windows still lists it
        monkeypatch.setattr(m.room, "default_microphone" if side == "microphone" else "default_speaker", lambda: 1 / 0)
    m.start()
    is_told(m, side)
    # The pill starts the clock first: that would take the warning away.
    assert m.app.played == ["start", "error"]
    names = m.app.overlay.names()
    assert names.index("set_meeting") < names.index("meeting_lost")
    since(m, SIDES[side][2])
    words = "the launch is on Monday"
    m.room.play(others(words) if side == "microphone" else me(words))
    m.stop()
    assert [(who, text) for _time, who, text in m.lines()] == [("Speaker 1" if side == "microphone" else "Me", words)]
    assert SIDES[side][2].partition("{}")[0] in m.saved()


def test_the_microphone_is_heard_again_once_the_speakers_are_gone(meetings):
    """They can't be heard in it any more, so nothing has to be ignored."""
    m = meetings()
    m.start()
    m.room.play(others("good morning shall we begin"))
    m.room.unplug("speakers")
    is_told(m, "speakers")
    m.room.play(me("the launch is on Monday", at=1.2))
    m.stop()
    assert m.lines()[-1][1:] == ("Me", "the launch is on Monday")


def test_the_other_side_can_end_up_as_me_once_the_speakers_are_gone(meetings):
    """As the sentence about the gap says."""
    m = meetings()
    m.start()
    m.room.play(me("good morning shall we begin"))
    m.room.unplug("speakers")
    is_told(m, "speakers")
    m.room.play(others("the launch is on Monday"))
    m.stop()
    assert {who for _time, who, _text in m.lines()} == {"Me"} and "the launch is on Monday" in m.saved()


@pytest.mark.parametrize("sides", [["microphone"], ["microphone", "speakers"]], ids=["one side", "both sides"])
def test_the_warning_does_not_wait_for_a_stalled_disk(meetings, monkeypatch, sides):
    m = meetings()
    m.start()
    m.room.play(me("the launch is on Monday"))
    disk, append = threading.Event(), type(m.app.meeting)._append

    def stalled(self, text):
        assert disk.wait(10)
        append(self, text)

    monkeypatch.setattr(type(m.app.meeting), "_append", stalled)
    for kind in ("exception", "error"):  # the log is on that disk too
        monkeypatch.setattr(meeting_module.log, kind, lambda *_args, **_more: disk.wait(10))
    if len(sides) == 1:
        monkeypatch.setattr(app_module.log, "error", lambda *_args: disk.wait(10))
    try:
        m.room.unplug(*sides)
        wait(lambda: m.errors()[-1:] == [STOPPED if len(sides) == 2 else SIDES["microphone"][0]])
        assert m.window("state")["live"]["status"] == ("writing" if len(sides) == 2 else "recording")
    finally:
        disk.set()
    if len(sides) == 2:
        wait(lambda: "Meeting notes are ready" in m.told, 10)
    else:
        m.stop()
    assert "the launch is on Monday" in m.saved()


def test_a_warning_that_fails_does_not_keep_the_gap_out_of_the_file(meetings, monkeypatch):
    m = meetings()
    m.start()
    m.room.play(me("the launch is on Monday"))
    monkeypatch.setattr(m.app.overlay, "meeting_lost", lambda _text: 1 / 0, raising=False)
    m.room.unplug("speakers")
    wait(lambda: SPEAKERS.partition("{}")[0] in m.saved())


def test_a_gap_that_cannot_be_written_is_told_and_saved_at_the_end(meetings, monkeypatch):
    m = meetings()
    m.start()
    m.room.play(me("the launch is on Monday"))
    with monkeypatch.context() as patch:
        patch.setattr(type(m.app.meeting), "_append", lambda _self, _text: 1 / 0)
        m.room.unplug("microphone")
        is_told(m, "microphone")
        wait(lambda: m.window("state")["live"]["total"] == 1)
    m.stop()
    assert MIC.partition("{}")[0] in m.saved()


def test_renaming_leaves_the_date_and_the_gap_alone(meetings):
    m = meetings()
    m.mac.notes = "# Launch with Speaker 1\n\n## Summary\n\nSpeaker 1 was not recorded from the start."
    m.start()
    m.room.play(others("good morning shall we begin"))
    m.room.unplug("speakers")
    is_told(m, "speakers")
    m.stop()
    before = m.saved()
    [listed] = m.window("state")["meetings"]
    gaps = m.window("meeting", id=listed["id"])["missing"]
    old = "Speaker 1"
    for new in ("speakers", "recorded", "10", "min", "Ann"):
        m.name(listed["id"], old, new)
        old = new
        assert m.window("meeting", id=listed["id"])["missing"] == gaps and len(gaps) == 1
        assert m.saved().split("\n")[1:5] == before.split("\n")[1:5]
    shown = m.window("meeting", id=listed["id"])
    assert shown["title"] == "Launch with Ann" and shown["entries"][0]["who"] == "Ann"
    assert "Ann was not Ann from the start." in shown["notes"]  # words of the notes that were the name do change


@pytest.mark.parametrize("note", ["The speakers were not recorded from 09:00:00, says Ann.",
                                  MIC.format("09:00:00")], ids=["starts like it", "the same words"])
def test_a_note_is_not_taken_for_a_gap(meetings, note):
    m = meetings()
    m.mac.notes = f"# Launch\n\n## Summary\n\n_{note}_"
    m.start()
    m.room.play(me("the launch is on Monday"))
    m.stop()
    [listed] = m.window("state")["meetings"]
    shown = m.window("meeting", id=listed["id"])
    assert shown["missing"] == [] and shown["notes"] == f"## Summary\n\n_{note}_"


@pytest.mark.parametrize("order", [["microphone", "speakers"], ["speakers", "microphone"], None],
                         ids=["microphone first", "speakers first", "at once"])
def test_when_both_sides_fail_the_meeting_ends_and_is_saved(meetings, order):
    m = meetings()
    m.start()
    theirs, mine = m.room.play(others("good morning shall we begin"), me("the launch is on Monday"))
    for sides in [[side] for side in order] if order else [["microphone", "speakers"]]:
        m.room.unplug(*sides)
        if order and sides == order[:1]:
            is_told(m, order[0])
    wait(lambda: len(m.told) == 2, 10)
    assert sorted(m.told) == ["Meeting notes are ready", STOPPED_NOTE]
    assert m.errors()[-1] == STOPPED and len(m.errors()) <= 2
    assert m.pill() == ["recording", "writing", "over"] and m.window("state")["live"] is None
    assert m.lines() == [(theirs, "Speaker 1", "good morning shall we begin"), (mine, "Me", "the launch is on Monday")]
    [listed] = m.window("state")["meetings"]
    missing = m.window("meeting", id=listed["id"])["missing"]
    assert sorted(re.sub(r"\d\d:\d\d:\d\d", "{}", gap) for gap in missing) == [SPEAKERS, MIC]
    m.room.unplugged.clear()  # plugged in again: the next meeting has both
    m.start()
    assert m.window("state")["live"]["missing"] == []


def test_when_neither_side_opens_the_owner_is_told_and_no_file_is_left(meetings):
    m = meetings()
    m.room.unplugged = {"microphone", "speakers"}
    m.app._on_action("meeting")
    wait(lambda: len(m.told) == 2)
    [ended] = [message for message in m.told if message != STOPPED_NOTE]
    assert ended.startswith("Meeting ended: no speech was captured. ")
    assert MIC.partition("{}")[0] in ended and SPEAKERS.partition("{}")[0] in ended
    assert m.errors()[-1] == STOPPED and m.pill() == ["recording", "writing", "over"] and m.files() == []


def test_a_meeting_after_an_offered_one_that_failed_is_not_stopped_by_that_call(meetings):
    m = meetings(meeting_auto_detect=True)
    zoom = r"C:\Zoom\Zoom.exe"
    m.microphone_use.start(zoom)
    m.microphone_use.wait(3)
    m.room.unplugged = {"microphone", "speakers"}
    m.app._on_action("take_notes")
    wait(lambda: m.app.meeting is None and len(m.told) == 2)
    m.room.unplugged.clear()
    m.start()
    m.microphone_use.stop(zoom)
    m.microphone_use.wait(60)
    assert m.window("state")["live"]["status"] == "recording"


@both
def test_without_the_pill_windows_tells_it(meetings, side):
    m = meetings(overlay="off")
    m.start()
    m.room.unplug(side)
    wait(lambda: m.told == [SIDES[side][0]])


def test_without_the_pill_the_end_of_both_is_told_once(meetings):
    m = meetings(overlay="off")
    m.start()
    m.room.unplug("microphone", "speakers")
    wait(lambda: any(message.startswith("Meeting ended") for message in m.told) and STOPPED in m.told)
    assert STOPPED_NOTE not in m.told


def test_a_device_that_fails_while_the_meeting_is_ending_is_not_reported(meetings, monkeypatch):
    m = meetings()
    m.start()
    m.room.play(me("the launch is on Monday"))

    def fail(side, close=m.room._close):
        close(side)
        raise RuntimeError("Error 0x88890004")

    monkeypatch.setattr(m.room, "_close", fail)
    m.stop()
    assert m.errors() == [] and "not recorded" not in m.saved()
    assert m.lines()[0][2] == "the launch is on Monday"


def test_what_was_said_is_kept_if_the_device_fails_just_after_stop(meetings, monkeypatch):
    m = meetings()
    m.start()
    m.room.play(me("the launch is on Monday"))
    record = m.room._record

    def fail(side, frames):
        if side == "microphone":
            m.app._on_action("stop_meeting")
            raise RuntimeError("Error 0x88890004")
        return record(side, frames)

    monkeypatch.setattr(m.room, "_record", fail)
    wait(lambda: m.told == ["Meeting notes are ready"], 10)
    assert m.errors() == [] and [text for _time, _who, text in m.lines()] == ["the launch is on Monday"]


def test_the_transcript_that_is_rescued_says_it_too(meetings, monkeypatch):
    m = meetings()
    m.start()
    m.room.play(me("the launch is on Monday"))
    m.room.unplug("speakers")
    is_told(m, "speakers")
    monkeypatch.setattr(m.app.meeting_brain, "meeting_notes", lambda *_args, **_more: 1 / 0)
    m.stop()
    assert m.told == ["The notes failed, but the transcript is saved"]
    [listed] = m.window("state")["meetings"]
    assert len(m.window("meeting", id=listed["id"])["missing"]) == 1
